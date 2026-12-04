from datetime import date

from flask_sqlalchemy import SQLAlchemy

db = SQLAlchemy()


class Category(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(50), unique=True, nullable=False)


class Wallet(db.Model):
    """Carteira: conta bancária, corretora, VR/VA, dinheiro... (dinheiros separados)."""
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(50), unique=True, nullable=False)
    kind = db.Column(db.String(12), nullable=False, default="conta")
    opening_cents = db.Column(db.Integer, nullable=False, default=0)  # saldo inicial
    currency = db.Column(db.String(3), nullable=False, default="BRL")  # moeda da carteira


class Transaction(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    description = db.Column(db.String(120), nullable=False)
    amount_cents = db.Column(db.Integer, nullable=False)  # centavos: sem erro de float
    kind = db.Column(db.String(7), nullable=False)  # "receita" ou "despesa"
    date = db.Column(db.Date, default=date.today, nullable=False, index=True)
    category_id = db.Column(db.Integer, db.ForeignKey("category.id"))
    category = db.relationship("Category")
    wallet_id = db.Column(db.Integer, db.ForeignKey("wallet.id"))
    wallet = db.relationship("Wallet")
    is_transfer = False  # usado pelas telas para listar lançamentos e transferências juntos


class Transfer(db.Model):
    """Movimento entre carteiras: não conta como receita nem despesa."""
    id = db.Column(db.Integer, primary_key=True)
    description = db.Column(db.String(120), default="")
    amount_cents = db.Column(db.Integer, nullable=False)  # na moeda da carteira de origem
    to_amount_cents = db.Column(db.Integer)  # na moeda do destino; vazio = mesma moeda
    date = db.Column(db.Date, default=date.today, nullable=False, index=True)
    from_wallet_id = db.Column(db.Integer, db.ForeignKey("wallet.id"), nullable=False)
    to_wallet_id = db.Column(db.Integer, db.ForeignKey("wallet.id"), nullable=False)
    is_transfer = True

    @property
    def received_cents(self):
        return self.amount_cents if self.to_amount_cents is None else self.to_amount_cents

    from_wallet = db.relationship("Wallet", foreign_keys=[from_wallet_id])
    to_wallet = db.relationship("Wallet", foreign_keys=[to_wallet_id])


class Budget(db.Model):
    """Orçamento mensal de uma categoria (month = 'AAAA-MM')."""
    __table_args__ = (db.UniqueConstraint("category_id", "month"),)
    id = db.Column(db.Integer, primary_key=True)
    category_id = db.Column(db.Integer, db.ForeignKey("category.id"), nullable=False)
    month = db.Column(db.String(7), nullable=False)
    amount_cents = db.Column(db.Integer, nullable=False)
    category = db.relationship("Category")


class Recurring(db.Model):
    """Lançamento mensal fixo: gera um lançamento real a cada vencimento (ver generate_recurring)."""
    id = db.Column(db.Integer, primary_key=True)
    description = db.Column(db.String(120), nullable=False)
    amount_cents = db.Column(db.Integer, nullable=False)
    kind = db.Column(db.String(7), nullable=False)  # "receita" ou "despesa"
    day = db.Column(db.Integer, nullable=False)  # dia do mês (1-31)
    next_due = db.Column(db.Date, nullable=False)  # próximo vencimento ainda não gerado
    end_date = db.Column(db.Date)
    active = db.Column(db.Boolean, nullable=False, default=True)
    category_id = db.Column(db.Integer, db.ForeignKey("category.id"))
    category = db.relationship("Category")
    wallet_id = db.Column(db.Integer, db.ForeignKey("wallet.id"), nullable=False)
    wallet = db.relationship("Wallet")


class Goal(db.Model):
    """Meta de economia: o progresso é o saldo da carteira vinculada."""
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(60), nullable=False)
    target_cents = db.Column(db.Integer, nullable=False)
    deadline = db.Column(db.Date)
    wallet_id = db.Column(db.Integer, db.ForeignKey("wallet.id"), nullable=False)
    wallet = db.relationship("Wallet")


class ExchangeRate(db.Model):
    """Cotação manual: quantos reais vale 1 unidade da moeda (rate_ppm = cotação x 1.000.000)."""
    id = db.Column(db.Integer, primary_key=True)
    currency = db.Column(db.String(3), unique=True, nullable=False)
    rate_ppm = db.Column(db.Integer, nullable=False)
    updated = db.Column(db.Date, nullable=False, default=date.today)
