import csv
import io
import os
import secrets
import time
from datetime import date, timedelta
from decimal import InvalidOperation

from flask import (Flask, abort, flash, jsonify, redirect, render_template, request,
                   send_from_directory, session, url_for, Response)
from flask import g as flask_g
from sqlalchemy import case, func, text

from helpers import (BASE, CURRENCIES, MONTHS, WALLET_KINDS, add_month, adjusted_opening, balance_series, brl,
                     clamp_day, compute_balances, dec, money, month_bounds, monthly_needed, months_until,
                     parse_amount, parse_rate, pending_dues, rate_csv, rate_text, to_base)
from models import Budget, Category, ExchangeRate, Goal, Recurring, Transaction, Transfer, Wallet, db

DEFAULT_CATEGORIES = ["Moradia", "Mercado", "Transporte", "Lazer",
                      "Saúde", "Educação", "Salário", "Outros"]
PUBLIC = {"login", "static", "manifest", "service_worker", "offline"}


class Bad(Exception):
    """Erro de validação com mensagem amigável."""


def ym(d):
    return d.strftime("%Y-%m")


def last_months(start, n=6):
    months = [start]
    for _ in range(n - 1):
        months.insert(0, month_bounds(ym(months[0]))[2])
    return months


def wallet_arg():
    """Lê ?carteira=<id> da URL; None se ausente ou inexistente."""
    raw = request.args.get("carteira", "")
    return int(raw) if raw.isdigit() and db.session.get(Wallet, int(raw)) else None


RECEIVED = func.coalesce(Transfer.to_amount_cents, Transfer.amount_cents)  # valor recebido no destino


def fx():
    """(cotações {moeda: ppm}, moeda de cada carteira {id: moeda}), calculado uma vez por requisição."""
    if "fx" not in flask_g:
        flask_g.fx = ({r.currency: r.rate_ppm for r in ExchangeRate.query}, {w.id: w.currency for w in Wallet.query})
    return flask_g.fx


def missing_rates():
    """Moedas usadas por carteiras que ainda não têm cotação cadastrada."""
    rates, cur_of = fx()
    return sorted({c for c in cur_of.values() if c != BASE and c not in rates})


def base_value(cents, wallet_id):
    """Converte centavos de uma carteira para reais pela cotação cadastrada."""
    rates, cur_of = fx()
    return to_base(cents, cur_of.get(wallet_id, BASE), rates)


def wallet_currency(wid):
    return fx()[1].get(wid, BASE) if wid else BASE


def totals(a, b, wid=None):
    """Receitas e despesas do período: em reais (convertidas) ou, filtrando uma carteira, na moeda dela."""
    q = (db.session.query(Transaction.wallet_id, Transaction.kind, func.sum(Transaction.amount_cents))
         .filter(Transaction.date >= a, Transaction.date < b))
    if wid:
        q = q.filter(Transaction.wallet_id == wid)
    inc = exp = 0
    for w, kind, total in q.group_by(Transaction.wallet_id, Transaction.kind).all():
        v = total if wid else base_value(total, w)
        if kind == "receita":
            inc += v
        else:
            exp += v
    return inc, exp


def category_rows(start, nxt, wid=None):
    """Gasto x orçamento de cada categoria no mês (orçamentos são globais, em reais)."""
    q = (db.session.query(Transaction.category_id, Transaction.wallet_id, func.sum(Transaction.amount_cents))
         .filter(Transaction.kind == "despesa", Transaction.date >= start, Transaction.date < nxt))
    if wid:
        q = q.filter(Transaction.wallet_id == wid)
    spent = {}
    for cid, w, total in q.group_by(Transaction.category_id, Transaction.wallet_id).all():
        spent[cid] = spent.get(cid, 0) + (total if wid else base_value(total, w))
    budgets = {} if wid else {b.category_id: b.amount_cents
                              for b in Budget.query.filter_by(month=ym(start))}
    rows = []
    for c in Category.query.order_by(Category.name):
        s, b = spent.get(c.id, 0), budgets.get(c.id, 0)
        rows.append({"id": c.id, "name": c.name, "spent": s, "budget": b,
                     "pct": round(s * 100 / b) if b else 0})
    if spent.get(None):
        rows.append({"id": None, "name": "Sem categoria", "spent": spent[None], "budget": 0, "pct": 0})
    return rows


def trend(start, n=6, wid=None):
    months = last_months(start, n)
    key = func.strftime("%Y-%m", Transaction.date)
    q = (db.session.query(key, Transaction.wallet_id, func.sum(Transaction.amount_cents))
         .filter(Transaction.kind == "despesa", Transaction.date >= months[0],
                 Transaction.date < month_bounds(ym(start))[1]))
    if wid:
        q = q.filter(Transaction.wallet_id == wid)
    data = {}
    for k, w, total in q.group_by(key, Transaction.wallet_id).all():
        data[k] = data.get(k, 0) + (total if wid else base_value(total, w))
    return [{"label": MONTHS[m.month - 1][:3], "value": data.get(ym(m), 0)} for m in months]


def wallet_balances(upto=None):
    """Saldo de cada carteira (id -> centavos): inicial + receitas - despesas +/- transferências.
    Com `upto`, considera só movimentos anteriores a essa data."""
    openings = {w.id: w.opening_cents for w in Wallet.query}
    q = (db.session.query(Transaction.wallet_id, Transaction.kind, func.sum(Transaction.amount_cents))
         .group_by(Transaction.wallet_id, Transaction.kind))
    if upto:
        q = q.filter(Transaction.date < upto)

    def transfers(col, amount):
        t = db.session.query(col, func.sum(amount)).group_by(col)
        return (t.filter(Transfer.date < upto) if upto else t).all()

    return compute_balances(openings, q.all(), transfers(Transfer.from_wallet_id, Transfer.amount_cents),
                            transfers(Transfer.to_wallet_id, RECEIVED))


def month_flow_by_wallet(start, nxt):
    flow = {}
    rows = (db.session.query(Transaction.wallet_id, Transaction.kind, func.sum(Transaction.amount_cents))
            .filter(Transaction.date >= start, Transaction.date < nxt)
            .group_by(Transaction.wallet_id, Transaction.kind).all())
    for wid, kind, total in rows:
        flow.setdefault(wid, {})[kind] = total
    return flow


def networth_trend(start, n=6):
    """Patrimônio total em reais ao fim de cada um dos últimos n meses (pela cotação atual das moedas)."""
    months = last_months(start, n)
    first, end = months[0], month_bounds(ym(start))[1]
    keys = [ym(m) for m in months]
    openings = {w.id: w.opening_cents for w in Wallet.query}
    kt, kf = func.strftime("%Y-%m", Transaction.date), func.strftime("%Y-%m", Transfer.date)
    amount = func.sum(Transaction.amount_cents)
    tx_before = (db.session.query(Transaction.wallet_id, Transaction.kind, amount)
                 .filter(Transaction.date < first).group_by(Transaction.wallet_id, Transaction.kind).all())
    tx_monthly = {}
    for k, w, kind, total in (db.session.query(kt, Transaction.wallet_id, Transaction.kind, amount)
                              .filter(Transaction.date >= first, Transaction.date < end)
                              .group_by(kt, Transaction.wallet_id, Transaction.kind).all()):
        tx_monthly.setdefault(k, []).append((w, kind, total))

    def transfers(col, value):
        before = (db.session.query(col, func.sum(value)).filter(Transfer.date < first).group_by(col).all())
        monthly = {}
        for k, w, total in (db.session.query(kf, col, func.sum(value))
                            .filter(Transfer.date >= first, Transfer.date < end).group_by(kf, col).all()):
            monthly.setdefault(k, []).append((w, total))
        return before, monthly

    out_before, out_monthly = transfers(Transfer.from_wallet_id, Transfer.amount_cents)
    in_before, in_monthly = transfers(Transfer.to_wallet_id, RECEIVED)
    series = balance_series(openings, tx_before, tx_monthly, out_before, in_before, out_monthly, in_monthly, keys)
    values = [sum(base_value(series[w][i], w) for w in series) for i in range(len(keys))]
    return [{"label": MONTHS[m.month - 1][:3], "value": v} for m, v in zip(months, values)]


def month_transfers_by_wallet(start, nxt):
    """{id_da_carteira: {"in": recebido, "out": enviado}} no mês, cada lado na moeda da própria carteira."""
    res = {}
    for key, col, value in (("out", Transfer.from_wallet_id, Transfer.amount_cents),
                            ("in", Transfer.to_wallet_id, RECEIVED)):
        rows = (db.session.query(col, func.sum(value))
                .filter(Transfer.date >= start, Transfer.date < nxt).group_by(col).all())
        for wid, total in rows:
            res.setdefault(wid, {})[key] = total
    return res


def month_transfers(start, nxt, wid=None, term=""):
    q = Transfer.query.filter(Transfer.date >= start, Transfer.date < nxt)
    if wid:
        q = q.filter((Transfer.from_wallet_id == wid) | (Transfer.to_wallet_id == wid))
    if term:
        q = q.filter(Transfer.description.ilike(f"%{term}%"))
    return q.all()


def merged_movements(txs, trs):
    """Lançamentos e transferências numa lista só, do mais recente ao mais antigo."""
    return sorted([*txs, *trs], key=lambda m: (m.date, m.is_transfer, m.id), reverse=True)


def migrate_db():
    """Atualiza bancos antigos (colunas novas) e garante a carteira padrão."""
    def columns(table):
        return [r[1] for r in db.session.execute(text(f'PRAGMA table_info("{table}")')).fetchall()]

    if "wallet_id" not in columns("transaction"):
        db.session.execute(text('ALTER TABLE "transaction" ADD COLUMN wallet_id INTEGER REFERENCES wallet(id)'))
    if "currency" not in columns("wallet"):
        db.session.execute(text("ALTER TABLE wallet ADD COLUMN currency VARCHAR(3) NOT NULL DEFAULT 'BRL'"))
    if "to_amount_cents" not in columns("transfer"):
        db.session.execute(text("ALTER TABLE transfer ADD COLUMN to_amount_cents INTEGER"))
    db.session.commit()
    if Wallet.query.count() == 0:
        db.session.add(Wallet(name="Carteira principal", kind="conta", opening_cents=0, currency=BASE))
        db.session.commit()
    first = Wallet.query.order_by(Wallet.id).first()
    Transaction.query.filter(Transaction.wallet_id.is_(None)).update({"wallet_id": first.id})
    db.session.commit()


def insights(rows, expense, prev_expense, cur=BASE):
    out = []
    over = [r for r in rows if r["budget"] and r["spent"] > r["budget"]]
    if over:
        r = max(over, key=lambda r: r["spent"] - r["budget"])
        out.append(f"{r['name']} está {round((r['spent'] - r['budget']) * 100 / r['budget'])}% acima do orçamento.")
    if prev_expense:
        diff = round((expense - prev_expense) * 100 / prev_expense)
        if diff > 0:
            out.append(f"Seus gastos subiram {diff}% em relação ao mês anterior.")
        elif diff < 0:
            out.append(f"Você gastou {-diff}% menos que no mês anterior.")
    if rows and rows[0]["spent"]:
        out.append(f"{rows[0]['name']} é a maior despesa do mês: {money(rows[0]['spent'], cur)}.")
    total_budget = sum(r["budget"] for r in rows)
    if total_budget and expense <= total_budget:
        out.append(f"Ainda restam {money(total_budget - expense, cur)} nos orçamentos do mês.")
    return out[:3]


_state = {"day": None}  # evita refazer a verificação dos recorrentes mais de uma vez por dia


def generate_recurring():
    """Cria os lançamentos dos recorrentes cujo vencimento já chegou. Idempotente: o vencimento é
    "reivindicado" com um UPDATE condicional, então dois processos nunca geram o mesmo lançamento."""
    today = date.today()
    if _state["day"] == today:
        return
    for r in Recurring.query.filter_by(active=True).all():
        dues, nxt, finished = pending_dues(r.next_due, r.day, today, r.end_date)
        if not dues and not finished:
            continue
        claimed = (Recurring.query.filter_by(id=r.id, next_due=r.next_due)
                   .update({"next_due": nxt, "active": not finished}))
        if claimed:
            for due in dues:
                db.session.add(Transaction(description=r.description, amount_cents=r.amount_cents,
                                           kind=r.kind, date=due, category_id=r.category_id,
                                           wallet_id=r.wallet_id))
        db.session.commit()
    _state["day"] = today


def create_app():
    app = Flask(__name__)
    os.makedirs(app.instance_path, exist_ok=True)
    key_file = os.path.join(app.instance_path, "secret.key")
    if not os.path.exists(key_file):
        with open(key_file, "w") as f:
            f.write(secrets.token_hex(32))
    with open(key_file) as f:
        file_key = f.read().strip()
    app.config.update(
        SQLALCHEMY_DATABASE_URI="sqlite:///gomorrah.db",
        SECRET_KEY=os.environ.get("SECRET_KEY") or file_key,
        SESSION_COOKIE_SAMESITE="Lax",
        PERMANENT_SESSION_LIFETIME=60 * 60 * 24 * 30,
        MAX_CONTENT_LENGTH=2 * 1024 * 1024,
    )
    password = os.environ.get("GOMORRAH_PASSWORD")
    db.init_app(app)

    with app.app_context():
        db.create_all()
        if Category.query.count() == 0:
            db.session.add_all(Category(name=n) for n in DEFAULT_CATEGORIES)
            db.session.commit()
        migrate_db()

    app.add_template_filter(brl, "brl")
    app.add_template_filter(dec, "dec")
    app.add_template_filter(money, "money")
    app.add_template_filter(rate_text, "rate_text")
    app.jinja_env.globals["CURRENCIES"] = CURRENCIES
    app.add_template_filter(lambda d: f"{MONTHS[d.month - 1]} de {d.year}", "mes_ano")
    app.jinja_env.globals["WALLET_KINDS"] = WALLET_KINDS

    @app.before_request
    def guard():
        if request.method == "POST":
            sent = request.form.get("csrf", "").encode()
            if not sent or not secrets.compare_digest(sent, session.get("csrf", "").encode()):
                abort(400)
        if password and not session.get("auth") and request.endpoint not in PUBLIC:
            return redirect(url_for("login", next=request.path))
        if request.endpoint not in PUBLIC:
            generate_recurring()

    @app.context_processor
    def inject():
        session.setdefault("csrf", secrets.token_urlsafe(16))
        return {"csrf": session["csrf"], "auth_on": bool(password)}

    # ---------- Acesso ----------
    @app.route("/entrar", methods=["GET", "POST"])
    def login():
        if not password:
            return redirect(url_for("index"))
        if request.method == "POST":
            if secrets.compare_digest(request.form.get("password", "").encode(), password.encode()):
                session.clear()
                session["auth"], session.permanent = True, True
                nxt = request.args.get("next", "")
                ok = nxt.startswith("/") and not nxt.startswith(("//", "/\\"))
                return redirect(nxt if ok else url_for("index"))
            time.sleep(1)
            flash("Senha incorreta.", "error")
        return render_template("login.html")

    @app.post("/sair")
    def logout():
        session.clear()
        return redirect(url_for("login"))

    # ---------- PWA ----------
    @app.route("/manifest.webmanifest")
    def manifest():
        icon = lambda n: {"src": url_for("static", filename=f"icons/icon-{n}.png"),
                          "sizes": f"{n}x{n}", "type": "image/png", "purpose": "any maskable"}
        resp = jsonify(name="Gomorrah", short_name="Gomorrah", lang="pt-BR", start_url="/",
                       scope="/", display="standalone", background_color="#0a1530",
                       theme_color="#0a1530", icons=[icon(192), icon(512)])
        resp.mimetype = "application/manifest+json"
        return resp

    @app.route("/sw.js")
    def service_worker():
        resp = send_from_directory(app.static_folder, "sw.js", mimetype="text/javascript")
        resp.headers["Cache-Control"] = "no-cache"
        return resp

    @app.route("/offline")
    def offline():
        return render_template("offline.html")

    # ---------- Painel ----------
    @app.route("/")
    def index():
        start, nxt, prev = month_bounds(request.args.get("mes"))
        wid = wallet_arg()
        income, expense = totals(start, nxt, wid)
        prev_expense = totals(prev, start, wid)[1]
        rows = sorted((r for r in category_rows(start, nxt, wid) if r["spent"] or r["budget"]),
                      key=lambda r: -r["spent"])
        total_budget = sum(r["budget"] for r in rows)
        series = trend(start, wid=wid)
        q = Transaction.query.filter(Transaction.date >= start, Transaction.date < nxt)
        if wid:
            q = q.filter(Transaction.wallet_id == wid)
        recent = merged_movements(q.order_by(Transaction.date.desc(), Transaction.id.desc()).limit(5).all(),
                                  month_transfers(start, nxt, wid))[:5]
        balances = wallet_balances(nxt)
        moved = month_transfers_by_wallet(start, nxt).get(wid, {}) if wid else {}
        return render_template(
            "index.html", month=start, prev=ym(prev), next=ym(nxt), income=income,
            expense=expense, balance=income - expense, rows=rows, total_budget=total_budget,
            budget_pct=round(expense * 100 / total_budget) if total_budget else 0,
            insights=insights(rows, expense, prev_expense, wallet_currency(wid)), trend=series,
            trend_max=max([m["value"] for m in series] + [1]), recent=recent, wid=wid,
            t_in=moved.get("in", 0), t_out=moved.get("out", 0),
            wlist=Wallet.query.order_by(Wallet.name).all(),
            wallet_balance=balances[wid] if wid else sum(base_value(v, w) for w, v in balances.items()),
            cur=wallet_currency(wid), missing=missing_rates())

    # ---------- Lançamentos ----------
    @app.route("/lancamentos")
    def transactions():
        start, nxt, prev = month_bounds(request.args.get("mes"))
        wid = wallet_arg()
        term = request.args.get("q", "").strip()
        kind = request.args.get("tipo", "")
        if kind not in ("receita", "despesa", "transferencia"):
            kind = ""
        cat = request.args.get("categoria", "")
        txs, trs = [], []
        if kind != "transferencia":
            q = Transaction.query.filter(Transaction.date >= start, Transaction.date < nxt)
            if wid:
                q = q.filter(Transaction.wallet_id == wid)
            if term:
                q = q.filter(Transaction.description.ilike(f"%{term}%"))
            if kind:
                q = q.filter(Transaction.kind == kind)
            if cat.isdigit():
                q = q.filter(Transaction.category_id == int(cat))
            txs = q.all()
        if kind in ("", "transferencia") and not cat.isdigit():  # transferência não tem categoria
            trs = month_transfers(start, nxt, wid, term)
        return render_template(
            "transactions.html", items=merged_movements(txs, trs), month=start, prev=ym(prev), next=ym(nxt),
            term=term, kind=kind, cat=cat, wid=wid, n_transfers=len(trs),
            categories=Category.query.order_by(Category.name).all(),
            wlist=Wallet.query.order_by(Wallet.name).all(),
            total=sum((t.amount_cents if wid else base_value(t.amount_cents, t.wallet_id))
                      * (1 if t.kind == "receita" else -1) for t in txs),
            cur=wallet_currency(wid))

    def form_values(tx=None):
        if tx:
            return {"description": tx.description, "kind": tx.kind, "amount": dec(tx.amount_cents),
                    "date": tx.date.isoformat(), "category_id": tx.category_id or "",
                    "wallet_id": tx.wallet_id or ""}
        first = Wallet.query.order_by(Wallet.id).first()
        return {"description": "", "kind": "despesa", "amount": "", "date": date.today().isoformat(),
                "category_id": "", "wallet_id": wallet_arg() or (first.id if first else "")}

    def save(tx):
        f, errors = request.form, []
        description = f.get("description", "").strip()
        if not description:
            errors.append("Informe uma descrição.")
        try:
            cents = parse_amount(f.get("amount", ""))
        except (InvalidOperation, ValueError, OverflowError):
            errors.append("Valor inválido. Use algo como 49,90.")
        kind = f.get("kind")
        if kind not in ("receita", "despesa"):
            errors.append("Escolha receita ou despesa.")
        try:
            when = date.fromisoformat(f.get("date", ""))
        except ValueError:
            errors.append("Data inválida.")
        w_raw, cat_raw = f.get("wallet_id", ""), f.get("category_id", "")
        wallet = db.session.get(Wallet, int(w_raw)) if w_raw.isdigit() else None
        if not wallet:
            errors.append("Escolha uma carteira.")
        category = db.session.get(Category, int(cat_raw)) if cat_raw.isdigit() else None
        if errors:
            return errors
        tx.description, tx.amount_cents, tx.kind = description[:120], cents, kind
        tx.date, tx.category, tx.wallet = when, category, wallet
        db.session.add(tx)
        db.session.commit()
        return []

    def render_form(tx, title):
        values = form_values(tx) if request.method == "GET" else request.form
        return render_template("form.html", title=title, v=values,
                               categories=Category.query.order_by(Category.name).all(),
                               wlist=Wallet.query.order_by(Wallet.name).all())

    @app.route("/lancamentos/novo", methods=["GET", "POST"])
    def new_transaction():
        if request.method == "POST":
            tx = Transaction()
            errors = save(tx)
            if not errors:
                flash("Lançamento salvo.")
                return redirect(url_for("index", mes=ym(tx.date)))
            for e in errors:
                flash(e, "error")
        return render_form(None, "Novo lançamento")

    @app.route("/lancamentos/<int:tx_id>/editar", methods=["GET", "POST"])
    def edit_transaction(tx_id):
        tx = db.session.get(Transaction, tx_id) or abort(404)
        if request.method == "POST":
            errors = save(tx)
            if not errors:
                flash("Lançamento atualizado.")
                return redirect(url_for("index", mes=ym(tx.date)))
            for e in errors:
                flash(e, "error")
        return render_form(tx, "Editar lançamento")

    @app.post("/lancamentos/<int:tx_id>/excluir")
    def delete_transaction(tx_id):
        tx = db.session.get(Transaction, tx_id) or abort(404)
        month = ym(tx.date)
        db.session.delete(tx)
        db.session.commit()
        flash("Lançamento excluído.")
        return redirect(url_for("transactions", mes=month))

    # ---------- Carteiras e transferências ----------
    def save_wallet(w):
        f, errors = request.form, []
        name, kind = f.get("name", "").strip()[:50], f.get("kind")
        if not name:
            errors.append("Informe um nome para a carteira.")
        elif Wallet.query.filter(func.lower(Wallet.name) == name.lower(), Wallet.id != (w.id or 0)).first():
            errors.append("Já existe uma carteira com esse nome.")
        if kind not in WALLET_KINDS:
            errors.append("Tipo de carteira inválido.")
        raw = f.get("opening", "").strip()
        try:
            opening = parse_amount(raw, allow_zero=True, allow_negative=True) if raw else 0
        except (InvalidOperation, ValueError, OverflowError):
            errors.append("Saldo inicial inválido. Use algo como 1500,00.")
        currency = w.currency if (w.id and wallet_in_use(w)) else f.get("currency", BASE)
        new_rate = None
        if currency not in CURRENCIES:
            errors.append("Moeda inválida.")
        elif currency != BASE and not ExchangeRate.query.filter_by(currency=currency).first():
            try:
                new_rate = parse_rate(f.get("rate", ""))
            except (InvalidOperation, ValueError, OverflowError):
                errors.append(f"Informe a cotação do {currency} em reais (ex.: 5,40).")
        if errors:
            return errors
        w.name, w.kind, w.opening_cents, w.currency = name, kind, opening, currency
        if new_rate:
            db.session.add(ExchangeRate(currency=currency, rate_ppm=new_rate, updated=date.today()))
        db.session.add(w)
        db.session.commit()
        return []

    @app.route("/carteiras")
    def wallets():
        start, nxt, prev = month_bounds(request.args.get("mes"))
        before, balances = wallet_balances(start), wallet_balances(nxt)
        flow, moved = month_flow_by_wallet(start, nxt), month_transfers_by_wallet(start, nxt)
        items = []
        for w in Wallet.query:
            f, m = flow.get(w.id, {}), moved.get(w.id, {})
            items.append({"w": w, "balance": balances[w.id], "start": before[w.id],
                          "base": base_value(balances[w.id], w.id),
                          "income": f.get("receita", 0), "expense": f.get("despesa", 0),
                          "t_in": m.get("in", 0), "t_out": m.get("out", 0)})
        items.sort(key=lambda i: -i["base"])
        positive = sum(max(i["base"], 0) for i in items)
        by_kind = {}
        for n, i in enumerate(items):
            i["color"] = n % 8
            i["width"] = max(i["base"], 0) * 100 / positive if positive else 0
            i["share"] = round(i["width"])
            by_kind[i["w"].kind] = by_kind.get(i["w"].kind, 0) + i["base"]
        series = networth_trend(start)
        transfers = sorted(month_transfers(start, nxt), key=lambda t: (t.date, t.id), reverse=True)
        return render_template(
            "wallets.html", month=start, prev=ym(prev), next=ym(nxt), items=items, positive=positive,
            total=sum(i["base"] for i in items), by_kind=by_kind, trend=series,
            trend_max=max([m["value"] for m in series] + [1]), transfers=transfers,
            moved=sum(base_value(i["t_out"], i["w"].id) for i in items),
            income=sum(base_value(i["income"], i["w"].id) for i in items),
            expense=sum(base_value(i["expense"], i["w"].id) for i in items),
            missing=missing_rates(), has_foreign=any(i["w"].currency != BASE for i in items))

    def wallet_in_use(w):
        return bool(Transaction.query.filter_by(wallet_id=w.id).count()
                    or Transfer.query.filter((Transfer.from_wallet_id == w.id) | (Transfer.to_wallet_id == w.id)).count()
                    or Recurring.query.filter_by(wallet_id=w.id).count()
                    or Goal.query.filter_by(wallet_id=w.id).count())

    def wallet_page(w, title):
        values = request.form if request.method == "POST" else (
            {"name": w.name, "kind": w.kind, "opening": dec(w.opening_cents), "currency": w.currency, "rate": ""}
            if w.id else {"name": "", "kind": "conta", "opening": "", "currency": BASE, "rate": ""})
        cur = (w.currency if w.id else None) or BASE
        calc = wallet_balances(date.today() + timedelta(days=1)).get(w.id, 0) if w.id else 0
        return render_template("wallet_form.html", title=title, v=values, creating=not w.id,
                               wallet_id=w.id, calc=calc, cur=cur, today=date.today().isoformat(),
                               locked=bool(w.id and wallet_in_use(w)), known_rates=sorted(fx()[0]))

    @app.route("/carteiras/nova", methods=["GET", "POST"])
    def new_wallet():
        w = Wallet()
        if request.method == "POST":
            errors = save_wallet(w)
            if not errors:
                flash("Carteira criada.")
                return redirect(url_for("wallets"))
            for e in errors:
                flash(e, "error")
        return wallet_page(w, "Nova carteira")

    @app.route("/carteiras/<int:wallet_id>/editar", methods=["GET", "POST"])
    def edit_wallet(wallet_id):
        w = db.session.get(Wallet, wallet_id) or abort(404)
        if request.method == "POST":
            errors = save_wallet(w)
            if not errors:
                flash("Carteira atualizada.")
                return redirect(url_for("wallets"))
            db.session.rollback()
            for e in errors:
                flash(e, "error")
        return wallet_page(w, "Editar carteira")

    @app.post("/carteiras/<int:wallet_id>/excluir")
    def delete_wallet(wallet_id):
        w = db.session.get(Wallet, wallet_id) or abort(404)
        used = (Transaction.query.filter_by(wallet_id=w.id).count()
                + Transfer.query.filter((Transfer.from_wallet_id == w.id) | (Transfer.to_wallet_id == w.id)).count()
                + Recurring.query.filter_by(wallet_id=w.id).count() + Goal.query.filter_by(wallet_id=w.id).count())
        if used:
            flash("Essa carteira tem movimentações, recorrentes ou metas vinculados.", "error")
        elif Wallet.query.count() <= 1:
            flash("Mantenha ao menos uma carteira.", "error")
        else:
            db.session.delete(w)
            db.session.commit()
            flash("Carteira excluída.")
        return redirect(url_for("wallets"))

    @app.post("/carteiras/<int:wallet_id>/conciliar")
    def reconcile_wallet(wallet_id):
        """Ajusta o saldo inicial para o saldo calculado bater com o saldo real informado (sem criar lançamentos)."""
        w = db.session.get(Wallet, wallet_id) or abort(404)
        try:
            real = parse_amount(request.form.get("real", ""), allow_zero=True, allow_negative=True)
            when = date.fromisoformat(request.form.get("date", ""))
            computed = wallet_balances(when + timedelta(days=1)).get(w.id, 0)
        except (InvalidOperation, ValueError, OverflowError):
            flash("Informe o saldo real (ex.: 1234,56) e uma data válida.", "error")
            return redirect(url_for("edit_wallet", wallet_id=w.id))
        old = w.opening_cents
        w.opening_cents = adjusted_opening(old, computed, real)
        db.session.commit()
        flash(f"Saldo inicial de {w.name} ajustado de {money(old, w.currency)} para {money(w.opening_cents, w.currency)}. "
              f"O saldo em {when:%d/%m/%Y} agora é {money(real, w.currency)}.")
        return redirect(url_for("wallets", mes=ym(when)))

    def save_transfer(tr):
        """Valida e grava a transferência. Devolve (erros, avisos)."""
        f, errors = request.form, []
        src = db.session.get(Wallet, int(f["from"])) if f.get("from", "").isdigit() else None
        dst = db.session.get(Wallet, int(f["to"])) if f.get("to", "").isdigit() else None
        if not src or not dst:
            errors.append("Escolha as duas carteiras.")
        elif src.id == dst.id:
            errors.append("Origem e destino precisam ser diferentes.")
        try:
            cents = parse_amount(f.get("amount", ""))
        except (InvalidOperation, ValueError, OverflowError):
            errors.append("Valor inválido. Use algo como 500,00.")
        to_cents = None
        if src and dst and src.id != dst.id and src.currency != dst.currency:
            try:
                to_cents = parse_amount(f.get("to_amount", ""))
            except (InvalidOperation, ValueError, OverflowError):
                errors.append(f"Informe o valor recebido em {dst.currency} (ex.: 100,00).")
        try:
            when = date.fromisoformat(f.get("date", ""))
        except ValueError:
            errors.append("Data inválida.")
        if errors:
            return errors, []
        tr.from_wallet, tr.to_wallet, tr.amount_cents, tr.date = src, dst, cents, when
        tr.to_amount_cents = to_cents
        tr.description = f.get("description", "").strip()[:120]
        db.session.add(tr)
        db.session.commit()
        warns = []
        if wallet_balances().get(src.id, 0) < 0:
            warns.append(f"Atenção: o saldo de {src.name} ficou negativo. Confira o saldo inicial e os "
                         "lançamentos dessa carteira.")
        return [], warns

    def transfer_page(tr):
        values = request.form if request.method == "POST" else (
            {"from": tr.from_wallet_id, "to": tr.to_wallet_id, "amount": dec(tr.amount_cents),
             "date": tr.date.isoformat(), "description": tr.description or "",
             "to_amount": dec(tr.to_amount_cents or 0)} if tr.id else
            {"from": request.args.get("de", ""), "to": request.args.get("para", ""), "amount": "",
             "date": date.today().isoformat(), "description": "", "to_amount": ""})
        return render_template("transfer_form.html", v=values, wlist=Wallet.query.order_by(Wallet.name).all(),
                               title="Editar transferência" if tr.id else "Transferir entre carteiras")

    @app.route("/transferencias/nova", methods=["GET", "POST"])
    def new_transfer():
        tr = Transfer()
        if request.method == "POST":
            errors, warns = save_transfer(tr)
            if not errors:
                flash("Transferência registrada.")
                for w in warns:
                    flash(w, "error")
                return redirect(url_for("wallets", mes=ym(tr.date)))
            for e in errors:
                flash(e, "error")
        return transfer_page(tr)

    @app.route("/transferencias/<int:tr_id>/editar", methods=["GET", "POST"])
    def edit_transfer(tr_id):
        tr = db.session.get(Transfer, tr_id) or abort(404)
        if request.method == "POST":
            errors, warns = save_transfer(tr)
            if not errors:
                flash("Transferência atualizada.")
                for w in warns:
                    flash(w, "error")
                return redirect(url_for("wallets", mes=ym(tr.date)))
            db.session.rollback()
            for e in errors:
                flash(e, "error")
        return transfer_page(tr)

    @app.post("/transferencias/<int:tr_id>/excluir")
    def delete_transfer(tr_id):
        tr = db.session.get(Transfer, tr_id) or abort(404)
        month = ym(tr.date)
        db.session.delete(tr)
        db.session.commit()
        flash("Transferência excluída.")
        back = request.form.get("next", "")  # volta para a tela de onde veio
        if back.startswith("/") and not back.startswith(("//", "/\\")):
            return redirect(back)
        return redirect(url_for("wallets", mes=month))

    # ---------- Recorrentes ----------
    def recurring_values(r=None):
        if r:
            return {"description": r.description, "kind": r.kind, "amount": dec(r.amount_cents),
                    "wallet_id": r.wallet_id, "category_id": r.category_id or "", "day": r.day,
                    "start": r.next_due.isoformat(), "end": r.end_date.isoformat() if r.end_date else ""}
        first = Wallet.query.order_by(Wallet.id).first()
        return {"description": "", "kind": "despesa", "amount": "", "wallet_id": first.id if first else "",
                "category_id": "", "day": date.today().day, "start": date.today().isoformat(), "end": ""}

    def save_recurring(r):
        f, errors = request.form, []
        description = f.get("description", "").strip()
        if not description:
            errors.append("Informe uma descrição.")
        try:
            cents = parse_amount(f.get("amount", ""))
        except (InvalidOperation, ValueError, OverflowError):
            errors.append("Valor inválido. Use algo como 1200,00.")
        kind = f.get("kind")
        if kind not in ("receita", "despesa"):
            errors.append("Escolha receita ou despesa.")
        day = f.get("day", "")
        if not (day.isdigit() and 1 <= int(day) <= 31):
            errors.append("O dia do mês deve estar entre 1 e 31.")
        try:
            start = date.fromisoformat(f.get("start", ""))
        except ValueError:
            errors.append("Data inicial inválida.")
        end = None
        if f.get("end"):
            try:
                end = date.fromisoformat(f["end"])
            except ValueError:
                errors.append("Data final inválida.")
        w_raw, c_raw = f.get("wallet_id", ""), f.get("category_id", "")
        wallet = db.session.get(Wallet, int(w_raw)) if w_raw.isdigit() else None
        if not wallet:
            errors.append("Escolha uma carteira.")
        category = db.session.get(Category, int(c_raw)) if c_raw.isdigit() else None
        if errors:
            return errors
        if end and end < start:
            return ["A data final deve ser depois da inicial."]
        due = clamp_day(start.year, start.month, int(day))
        if due < start:
            due = add_month(due, int(day))
        r.description, r.amount_cents, r.kind, r.day = description[:120], cents, kind, int(day)
        r.next_due, r.end_date, r.wallet, r.category = due, end, wallet, category
        if r.id is None:
            r.active = True
        db.session.add(r)
        db.session.commit()
        _state["day"] = None  # gera já o que estiver vencido
        return []

    def recurring_page(r, title):
        values = request.form if request.method == "POST" else recurring_values(r if r.id else None)
        return render_template("recurring_form.html", title=title, v=values,
                               categories=Category.query.order_by(Category.name).all(),
                               wlist=Wallet.query.order_by(Wallet.name).all())

    @app.route("/recorrentes")
    def recurrings():
        items = Recurring.query.order_by(Recurring.description).all()
        active = [r for r in items if r.active]
        month_end = month_bounds(None)[1]
        val = lambda r: base_value(r.amount_cents, r.wallet_id)
        return render_template(
            "recurrings.html", items=items, missing=missing_rates(),
            inc=sum(val(r) for r in active if r.kind == "receita"),
            exp=sum(val(r) for r in active if r.kind == "despesa"),
            pending=sum(val(r) if r.kind == "receita" else -val(r) for r in active if r.next_due < month_end))

    @app.route("/recorrentes/novo", methods=["GET", "POST"])
    def new_recurring():
        r = Recurring()
        if request.method == "POST":
            errors = save_recurring(r)
            if not errors:
                flash("Recorrente criado.")
                return redirect(url_for("recurrings"))
            for e in errors:
                flash(e, "error")
        return recurring_page(r, "Novo recorrente")

    @app.route("/recorrentes/<int:rec_id>/editar", methods=["GET", "POST"])
    def edit_recurring(rec_id):
        r = db.session.get(Recurring, rec_id) or abort(404)
        if request.method == "POST":
            errors = save_recurring(r)
            if not errors:
                flash("Recorrente atualizado.")
                return redirect(url_for("recurrings"))
            db.session.rollback()
            for e in errors:
                flash(e, "error")
        return recurring_page(r, "Editar recorrente")

    @app.post("/recorrentes/<int:rec_id>/alternar")
    def toggle_recurring(rec_id):
        r = db.session.get(Recurring, rec_id) or abort(404)
        r.active = not r.active
        if r.active:  # ao retomar, não gera o que venceu durante a pausa
            while r.next_due < date.today():
                r.next_due = add_month(r.next_due, r.day)
        db.session.commit()
        flash("Recorrente retomado." if r.active else "Recorrente pausado.")
        return redirect(url_for("recurrings"))

    @app.post("/recorrentes/<int:rec_id>/excluir")
    def delete_recurring(rec_id):
        r = db.session.get(Recurring, rec_id) or abort(404)
        db.session.delete(r)
        db.session.commit()
        flash("Recorrente excluído. Os lançamentos já criados foram mantidos.")
        return redirect(url_for("recurrings"))

    # ---------- Metas de economia ----------
    def save_goal(g):
        f, errors = request.form, []
        name = f.get("name", "").strip()[:60]
        if not name:
            errors.append("Informe um nome para a meta.")
        try:
            target = parse_amount(f.get("target", ""))
        except (InvalidOperation, ValueError, OverflowError):
            errors.append("Valor da meta inválido. Use algo como 20000,00.")
        w_raw = f.get("wallet_id", "")
        wallet = db.session.get(Wallet, int(w_raw)) if w_raw.isdigit() else None
        if not wallet:
            errors.append("Escolha a carteira onde o dinheiro será guardado.")
        deadline = None
        if f.get("deadline"):
            try:
                deadline = date.fromisoformat(f["deadline"])
            except ValueError:
                errors.append("Prazo inválido.")
        if errors:
            return errors
        g.name, g.target_cents, g.wallet, g.deadline = name, target, wallet, deadline
        db.session.add(g)
        db.session.commit()
        return []

    def goal_page(g, title):
        values = request.form if request.method == "POST" else (
            {"name": g.name, "target": dec(g.target_cents), "wallet_id": g.wallet_id,
             "deadline": g.deadline.isoformat() if g.deadline else ""} if g.id else
            {"name": "", "target": "", "wallet_id": "", "deadline": ""})
        return render_template("goal_form.html", title=title, v=values,
                               wlist=Wallet.query.order_by(Wallet.name).all())

    @app.route("/metas")
    def goals():
        today, bal, items = date.today(), wallet_balances(), []
        for g in Goal.query.order_by(Goal.name):
            saved = max(bal.get(g.wallet_id, 0), 0)
            remaining = max(g.target_cents - saved, 0)
            late = bool(g.deadline and g.deadline < today and remaining)
            running = bool(g.deadline and not late and remaining)
            items.append({"g": g, "saved": saved, "remaining": remaining, "done": remaining == 0,
                          "late": late, "pct": min(round(saved * 100 / g.target_cents), 100),
                          "months": months_until(g.deadline, today) if running else 0,
                          "per_month": monthly_needed(remaining, g.deadline, today) if running else 0})
        return render_template("goals.html", items=items)

    @app.route("/metas/nova", methods=["GET", "POST"])
    def new_goal():
        g = Goal()
        if request.method == "POST":
            errors = save_goal(g)
            if not errors:
                flash("Meta criada.")
                return redirect(url_for("goals"))
            for e in errors:
                flash(e, "error")
        return goal_page(g, "Nova meta")

    @app.route("/metas/<int:goal_id>/editar", methods=["GET", "POST"])
    def edit_goal(goal_id):
        g = db.session.get(Goal, goal_id) or abort(404)
        if request.method == "POST":
            errors = save_goal(g)
            if not errors:
                flash("Meta atualizada.")
                return redirect(url_for("goals"))
            db.session.rollback()
            for e in errors:
                flash(e, "error")
        return goal_page(g, "Editar meta")

    @app.post("/metas/<int:goal_id>/excluir")
    def delete_goal(goal_id):
        g = db.session.get(Goal, goal_id) or abort(404)
        db.session.delete(g)
        db.session.commit()
        flash("Meta excluída.")
        return redirect(url_for("goals"))

    # ---------- Cotações ----------
    @app.route("/cotacoes", methods=["GET", "POST"])
    def rates():
        if request.method == "POST":
            code = request.form.get("currency", "")
            try:
                ppm = parse_rate(request.form.get("rate", ""))
            except (InvalidOperation, ValueError, OverflowError):
                flash("Cotação inválida. Use algo como 5,40.", "error")
                return redirect(url_for("rates"))
            if code not in CURRENCIES or code == BASE:
                flash("Escolha uma moeda diferente do real.", "error")
                return redirect(url_for("rates"))
            row = ExchangeRate.query.filter_by(currency=code).first()
            if row:
                row.rate_ppm, row.updated = ppm, date.today()
            else:
                db.session.add(ExchangeRate(currency=code, rate_ppm=ppm, updated=date.today()))
            db.session.commit()
            flash(f"Cotação do {code} atualizada: R$ {rate_text(ppm)}.")
            return redirect(url_for("rates"))
        current = {r.currency: r for r in ExchangeRate.query}
        used = {}
        for w in Wallet.query.order_by(Wallet.name):
            used.setdefault(w.currency, []).append(w.name)
        rows = [{"code": c, "symbol": CURRENCIES[c][0], "name": CURRENCIES[c][1], "rate": current.get(c),
                 "wallets": used.get(c, [])} for c in CURRENCIES if c != BASE]
        return render_template("rates.html", rows=rows, missing=missing_rates())

    # ---------- Orçamentos ----------
    @app.route("/orcamentos", methods=["GET", "POST"])
    def budgets():
        if request.method == "POST":
            start = month_bounds(request.form.get("mes"))[0]
            bad = 0
            for c in Category.query.all():
                raw = request.form.get(f"b_{c.id}", "").strip()
                try:
                    cents = parse_amount(raw, allow_zero=True) if raw else 0
                except (InvalidOperation, ValueError, OverflowError):
                    bad += 1
                    continue
                row = Budget.query.filter_by(category_id=c.id, month=ym(start)).first()
                if cents == 0 and row:
                    db.session.delete(row)
                elif cents and row:
                    row.amount_cents = cents
                elif cents:
                    db.session.add(Budget(category_id=c.id, month=ym(start), amount_cents=cents))
            db.session.commit()
            flash("Orçamento salvo." if not bad else f"Salvo, mas {bad} valor(es) inválido(s) foram ignorados.",
                  "error" if bad else "ok")
            return redirect(url_for("budgets", mes=ym(start)))
        start, nxt, prev = month_bounds(request.args.get("mes"))
        rows = [r for r in category_rows(start, nxt) if r["id"] is not None]
        return render_template("budgets.html", rows=rows, month=start, prev=ym(prev), next=ym(nxt),
                               total_budget=sum(r["budget"] for r in rows),
                               total_spent=sum(r["spent"] for r in rows))

    @app.post("/orcamentos/copiar")
    def copy_budgets():
        start, _, prev = month_bounds(request.form.get("mes"))
        have = {b.category_id for b in Budget.query.filter_by(month=ym(start))}
        copied = 0
        for b in Budget.query.filter_by(month=ym(prev)):
            if b.category_id not in have:
                db.session.add(Budget(category_id=b.category_id, month=ym(start), amount_cents=b.amount_cents))
                copied += 1
        db.session.commit()
        flash(f"{copied} orçamento(s) copiado(s) do mês anterior.")
        return redirect(url_for("budgets", mes=ym(start)))

    # ---------- Ajustes, categorias e dados ----------
    @app.route("/ajustes")
    def settings():
        usage = dict(db.session.query(Transaction.category_id, func.count(Transaction.id))
                     .group_by(Transaction.category_id).all())
        return render_template("settings.html", usage=usage,
                               categories=Category.query.order_by(Category.name).all())

    @app.post("/categorias")
    def add_category():
        name = request.form.get("name", "").strip()[:50]
        if not name:
            flash("Informe um nome para a categoria.", "error")
        elif Category.query.filter(func.lower(Category.name) == name.lower()).first():
            flash("Essa categoria já existe.", "error")
        else:
            db.session.add(Category(name=name))
            db.session.commit()
            flash("Categoria criada.")
        return redirect(url_for("settings"))

    @app.post("/categorias/<int:cat_id>/excluir")
    def delete_category(cat_id):
        cat = db.session.get(Category, cat_id) or abort(404)
        if Transaction.query.filter_by(category_id=cat.id).count() or Recurring.query.filter_by(category_id=cat.id).count():
            flash("Essa categoria tem lançamentos. Mude-os de categoria antes de excluir.", "error")
        else:
            Budget.query.filter_by(category_id=cat.id).delete()
            db.session.delete(cat)
            db.session.commit()
            flash("Categoria excluída.")
        return redirect(url_for("settings"))

    @app.route("/dados/exportar.csv")
    def export_csv():
        out = io.StringIO()
        wr = csv.writer(out)
        wr.writerow(["tipo", "data", "valor", "categoria", "descricao", "carteira", "destino", "moeda", "valor_destino"])
        num = lambda c: f"{c / 100:.2f}"
        for r in ExchangeRate.query.order_by(ExchangeRate.currency):
            wr.writerow(["cotacao", r.updated.isoformat(), rate_csv(r.rate_ppm), "", "", "", "", r.currency, ""])
        for wl in Wallet.query.order_by(Wallet.id):
            wr.writerow(["carteira", "", num(wl.opening_cents), "", wl.kind, wl.name, "", wl.currency, ""])
        for t in Transaction.query.order_by(Transaction.date, Transaction.id):
            wr.writerow([t.kind, t.date.isoformat(), num(t.amount_cents),
                         t.category.name if t.category else "", t.description,
                         t.wallet.name if t.wallet else "", "", "", ""])
        for tr in Transfer.query.order_by(Transfer.date, Transfer.id):
            wr.writerow(["transferencia", tr.date.isoformat(), num(tr.amount_cents), "",
                         tr.description or "", tr.from_wallet.name, tr.to_wallet.name, "",
                         "" if tr.to_amount_cents is None else num(tr.to_amount_cents)])
        for b in Budget.query.order_by(Budget.month):
            wr.writerow(["orcamento", f"{b.month}-01", num(b.amount_cents), b.category.name, "", "", "", "", ""])
        return Response("\ufeff" + out.getvalue(), mimetype="text/csv", headers={
            "Content-Disposition": f"attachment; filename=gomorrah-{date.today().isoformat()}.csv"})

    @app.post("/dados/importar")
    def import_csv():
        f = request.files.get("file")
        if not f or not f.filename:
            flash("Escolha um arquivo CSV.", "error")
            return redirect(url_for("settings"))
        try:
            text_ = f.read().decode("utf-8-sig")
        except UnicodeDecodeError:
            flash("O arquivo precisa estar em UTF-8.", "error")
            return redirect(url_for("settings"))
        cats = {c.name.lower(): c for c in Category.query}
        wallets_by = {w.name.lower(): w for w in Wallet.query}

        def wallet_named(name):
            name = name.strip()[:50]
            if not name:
                return Wallet.query.order_by(Wallet.id).first()
            wl = wallets_by.get(name.lower())
            if not wl:
                wl = Wallet(name=name, kind="conta", opening_cents=0)
                db.session.add(wl)
                db.session.flush()
                wallets_by[name.lower()] = wl
            return wl

        ok, errors = 0, []
        for n, row in enumerate(csv.DictReader(io.StringIO(text_)), start=2):
            try:
                kind = (row.get("tipo") or "").strip().lower()
                if kind not in ("receita", "despesa", "transferencia", "orcamento", "carteira", "cotacao"):
                    raise Bad("tipo deve ser receita, despesa, transferencia, orcamento, carteira ou cotacao")
                w_name, w_dest = (row.get("carteira") or "").strip(), (row.get("destino") or "").strip()
                if kind == "cotacao":
                    code = (row.get("moeda") or "").strip().upper()
                    if code not in CURRENCIES or code == BASE:
                        raise Bad("cotação precisa de uma moeda válida diferente de BRL")
                    ppm = parse_rate(row.get("valor") or "")
                    when_r = date.fromisoformat((row.get("data") or "").strip() or date.today().isoformat())
                    rate = ExchangeRate.query.filter_by(currency=code).first()
                    if rate:
                        rate.rate_ppm, rate.updated = ppm, when_r
                    else:
                        db.session.add(ExchangeRate(currency=code, rate_ppm=ppm, updated=when_r))
                    ok += 1
                    continue
                if kind == "carteira":
                    if not w_name:
                        raise Bad("carteira sem nome")
                    wl = wallet_named(w_name)
                    wl.opening_cents = parse_amount(row.get("valor") or "", allow_zero=True, allow_negative=True)
                    k = (row.get("descricao") or "").strip().lower()
                    if k in WALLET_KINDS:
                        wl.kind = k
                    code = (row.get("moeda") or "").strip().upper()
                    if code:
                        if code not in CURRENCIES:
                            raise Bad("moeda inválida")
                        if code != wl.currency and wallet_in_use(wl):
                            raise Bad("a carteira já tem movimentações em outra moeda")
                        wl.currency = code
                    ok += 1
                    continue
                when = date.fromisoformat((row.get("data") or "").strip())
                cents = parse_amount(row.get("valor") or "", allow_zero=kind == "orcamento")
                name = (row.get("categoria") or "").strip()[:50]
                cat = None
                if name:
                    cat = cats.get(name.lower())
                    if not cat:
                        cat = Category(name=name)
                        db.session.add(cat)
                        db.session.flush()
                        cats[name.lower()] = cat
                if kind == "orcamento":
                    if not cat:
                        raise Bad("orçamento precisa de categoria")
                    b = Budget.query.filter_by(category_id=cat.id, month=ym(when)).first()
                    if b:
                        b.amount_cents = cents
                    else:
                        db.session.add(Budget(category_id=cat.id, month=ym(when), amount_cents=cents))
                elif kind == "transferencia":
                    if not w_name or not w_dest:
                        raise Bad("transferência precisa de carteira e destino")
                    src, dst = wallet_named(w_name), wallet_named(w_dest)
                    if src.id == dst.id:
                        raise Bad("origem e destino iguais")
                    to_cents = None
                    if (row.get("valor_destino") or "").strip():
                        to_cents = parse_amount(row["valor_destino"])
                    if src.currency != dst.currency and to_cents is None:
                        raise Bad("transferência entre moedas diferentes precisa de valor_destino")
                    if src.currency == dst.currency:
                        to_cents = None
                    db.session.add(Transfer(from_wallet=src, to_wallet=dst, amount_cents=cents, to_amount_cents=to_cents, date=when,
                                            description=(row.get("descricao") or "").strip()[:120]))
                else:
                    desc = (row.get("descricao") or "").strip()
                    if not desc:
                        raise Bad("descrição vazia")
                    db.session.add(Transaction(description=desc[:120], amount_cents=cents, kind=kind,
                                               date=when, category=cat, wallet=wallet_named(w_name)))
                ok += 1
            except Bad as e:
                errors.append(f"linha {n}: {e}")
            except (ValueError, InvalidOperation, OverflowError):
                errors.append(f"linha {n}: data ou valor inválido")
        db.session.commit()
        msg = f"{ok} linha(s) importada(s)."
        if errors:
            msg += f" {len(errors)} com erro (" + "; ".join(errors[:4]) + (" …)" if len(errors) > 4 else ")")
        flash(msg, "error" if errors else "ok")
        return redirect(url_for("settings"))

    return app


app = create_app()

if __name__ == "__main__":
    app.run(debug=True)
