import calendar
import re
from datetime import date
from decimal import Decimal, InvalidOperation

WALLET_KINDS = {"conta": "Conta bancária", "corretora": "Corretora / investimentos",
                "beneficio": "Benefício (VR/VA)", "dinheiro": "Dinheiro", "outro": "Outro"}

MONTHS = ["janeiro", "fevereiro", "março", "abril", "maio", "junho", "julho",
          "agosto", "setembro", "outubro", "novembro", "dezembro"]


BASE = "BRL"  # moeda-base dos totais
CURRENCIES = {
    "BRL": ("R$", "Real brasileiro"),
    "USD": ("$", "Dólar americano"), "EUR": ("€", "Euro"), "GBP": ("£", "Libra esterlina"),
    "CHF": ("CHF", "Franco suíço"),
    "CNY": ("CNY¥", "Yuan chinês"), "JPY": ("JPY¥", "Iene japonês"),
    "CAD": ("C$", "Dólar canadense"), "AUD": ("A$", "Dólar australiano"),
    "RUB": ("₽", "Rublo russo"),
    "MXN": ("MX$", "Peso mexicano"), "ARS": ("AR$", "Peso argentino"), "CLP": ("CL$", "Peso chileno"), "COP": ("CO$", "Peso colombiano"), "UYU": ("$U", "Peso uruguaio"),
}


def money(cents, currency=BASE):
    """Centavos -> 'R$ 1.234,56' / 'US$ 1.234,56' / '-€ 10,00' (todas as moedas aceitas têm 2 casas)."""
    symbol = CURRENCIES.get(currency, (currency,))[0]
    s = f"{abs(cents) / 100:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return f"{'-' if cents < 0 else ''}{symbol} {s}"


def brl(cents):
    return money(cents, BASE)


def convert(cents, ppm):
    """Centavos x cotação (ppm = cotação x 1.000.000), arredondado ao centavo mais próximo."""
    n = cents * ppm
    q, r = divmod(abs(n), 1_000_000)
    if r * 2 >= 1_000_000:
        q += 1
    return q if n >= 0 else -q


def to_base(cents, currency, rates):
    """Converte para a moeda-base. rates: {moeda: ppm}. Moeda sem cotação vale 0 (a tela avisa)."""
    return cents if currency == BASE else convert(cents, rates.get(currency, 0))


def parse_rate(raw):
    """'5,4321' ou '5.4321' -> 5432100 (ppm). Levanta InvalidOperation se inválida."""
    raw = raw.strip().replace(" ", "")
    if "," in raw:
        raw = raw.replace(".", "").replace(",", ".")
    value = Decimal(raw)
    if not value.is_finite() or value <= 0 or value >= Decimal("1000000"):
        raise InvalidOperation
    ppm = int((value * 1_000_000).to_integral_value())
    if ppm <= 0:
        raise InvalidOperation
    return ppm


def rate_csv(ppm):
    return f"{ppm // 1_000_000}.{ppm % 1_000_000:06d}"


def rate_text(ppm):
    return rate_csv(ppm).rstrip("0").rstrip(".").replace(".", ",")


def dec(cents):
    """Centavos -> texto para campos de formulário ('' quando zero)."""
    return f"{cents / 100:.2f}".replace(".", ",") if cents else ""


def month_bounds(ym):
    """'YYYY-MM' (ou None) -> (início do mês, início do próximo, início do anterior)."""
    try:
        year, month = (int(p) for p in ym.split("-"))
        start = date(year, month, 1)
    except (AttributeError, ValueError):
        today = date.today()
        start = date(today.year, today.month, 1)
    nxt = date(start.year + (start.month == 12), start.month % 12 + 1, 1)
    prev = date(start.year - (start.month == 1), (start.month - 2) % 12 + 1, 1)
    return start, nxt, prev


def parse_amount(raw, allow_zero=False, allow_negative=False):
    """'1.234,56', '1.234' (= 1234), '49.90', '-1500,00' -> centavos. Levanta InvalidOperation se inválido.
    Valores negativos só são aceitos com allow_negative=True (ex.: saldo inicial devedor)."""
    raw = raw.strip().replace("R$", "").replace(" ", "").replace("\u2212", "-")
    negative = raw.startswith("-")
    if negative:
        raw = raw[1:]
    if "," in raw:
        raw = raw.replace(".", "").replace(",", ".")
    elif re.fullmatch(r"\d{1,3}(\.\d{3})+", raw):
        raw = raw.replace(".", "")
    value = Decimal(raw)
    if not value.is_finite() or value < 0 or value > Decimal("999999999"):
        raise InvalidOperation
    if negative:
        if not allow_negative:
            raise InvalidOperation
        value = -value
    if value == 0 and not allow_zero:
        raise InvalidOperation
    return int((value * 100).to_integral_value())


def clamp_day(year, month, day):
    """Data com o dia pedido, limitado ao último dia do mês (dia 31 em fevereiro -> 28/29)."""
    return date(year, month, min(day, calendar.monthrange(year, month)[1]))


def add_month(d, day):
    """Próxima ocorrência mensal depois de `d`, sempre no dia `day` (sem 'derivar' de 31 para 28)."""
    return clamp_day(d.year + (d.month == 12), d.month % 12 + 1, day)


def pending_dues(next_due, day, today, end_date=None):
    """Vencimentos já ocorridos (<= hoje), o próximo vencimento e se a série terminou (passou de end_date)."""
    dues = []
    while next_due <= today and not (end_date and next_due > end_date):
        dues.append(next_due)
        next_due = add_month(next_due, day)
    return dues, next_due, bool(end_date and next_due > end_date)


def months_until(deadline, today):
    return max((deadline.year - today.year) * 12 + deadline.month - today.month, 1)


def monthly_needed(remaining, deadline, today):
    """Quanto guardar por mês (arredondado para cima) para atingir a meta até o prazo."""
    return -(-remaining // months_until(deadline, today)) if remaining > 0 else 0


def compute_balances(openings, tx_rows, out_rows, in_rows):
    """Saldo de cada carteira. openings: {id: saldo inicial}; tx_rows: [(id, "receita"/"despesa", total)];
    out_rows / in_rows: [(id, total)] de transferências enviadas / recebidas."""
    bal = dict(openings)
    for wid, kind, total in tx_rows:
        if wid in bal:
            bal[wid] += total if kind == "receita" else -total
    for wid, total in out_rows:
        if wid in bal:
            bal[wid] -= total
    for wid, total in in_rows:
        if wid in bal:
            bal[wid] += total
    return bal


def networth_series(opening_total, net_before, monthly_net, month_keys):
    """Patrimônio total ao fim de cada mês. Transferências somam zero no total, então só receitas e
    despesas importam. net_before: (receitas - despesas) antes do 1º mês; monthly_net: {'AAAA-MM': líquido}."""
    out, running = [], opening_total + net_before
    for key in month_keys:
        running += monthly_net.get(key, 0)
        out.append(running)
    return out


def adjusted_opening(opening, computed, real):
    """Novo saldo inicial para que o saldo calculado (`computed`) passe a ser o saldo real (`real`)."""
    return opening + real - computed


def balance_series(openings, tx_before, tx_monthly, out_before, in_before, out_monthly, in_monthly, month_keys):
    """Saldo de cada carteira ao fim de cada mês: {id: [saldo_mês_1, saldo_mês_2, ...]}.
    *_before: linhas anteriores ao 1º mês; *_monthly: {'AAAA-MM': [linhas]} (mesmo formato de compute_balances)."""
    bal = compute_balances(openings, tx_before, out_before, in_before)
    series = {w: [] for w in openings}
    for key in month_keys:
        bal = compute_balances(bal, tx_monthly.get(key, []), out_monthly.get(key, []), in_monthly.get(key, []))
        for w in openings:
            series[w].append(bal[w])
    return series
