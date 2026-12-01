"""
Seed de 200 notas fiscais FICTÍCIAS de fazendas para povoar o banco do CASHFLOW
e dar material para as consultas do RAG (Simples e Embeddings).

Todos os nomes, CNPJs e CPFs são inventados (os dígitos verificadores são
válidos apenas para passar em validações de formato).

O script é idempotente: cada nota é identificada pelo nome do arquivo PDF
(DocumentoPDF.nome_arquivo). Se ele já existir no banco, a nota é ignorada.
Titulares, parceiros e categorias são reaproveitados quando já existem
(busca por CPF/CNPJ e pelo nome da categoria).

Banco: PostgreSQL (o mesmo da produção no Render). A conexão vem da
variável DATABASE_URL; outros bancos são recusados.

Uso:
    # usa a DATABASE_URL (PostgreSQL) do ambiente / .env
    python scripts/seed_notas_fazendas.py

    # apenas mostra o que seria criado, sem gravar
    python scripts/seed_notas_fazendas.py --dry-run
"""
import argparse
import os
import random
import sys
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv  # noqa: E402
from sqlmodel import Session, SQLModel, create_engine, select  # noqa: E402

import models  # noqa: E402,F401  (registra todas as tabelas no metadata)
from models.financeiro import (  # noqa: E402
    STATUS_ATIVO,
    Categoria,
    DepositoBaixa,
    DocumentoPDF,
    Parceiro,
    Parcela,
    RegistroCategoria,
    RegistroFinanceiro,
    Titular,
)

QTD_NOTAS = 200
SEMENTE = 2026  # random determinístico: rodar de novo gera as mesmas notas


# ------------------------------------------------------------------
# Geração de CPF/CNPJ fictícios com dígitos verificadores válidos
# ------------------------------------------------------------------
def _dv(digitos, pesos):
    soma = sum(d * p for d, p in zip(digitos, pesos))
    resto = soma % 11
    return 0 if resto < 2 else 11 - resto


def gerar_cnpj(rng):
    base = [rng.randint(0, 9) for _ in range(8)] + [0, 0, 0, 1]
    d1 = _dv(base, [5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2])
    d2 = _dv(base + [d1], [6, 5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2])
    n = "".join(map(str, base + [d1, d2]))
    return f"{n[:2]}.{n[2:5]}.{n[5:8]}/{n[8:12]}-{n[12:]}"


def gerar_cpf(rng):
    base = [rng.randint(0, 9) for _ in range(9)]
    d1 = _dv(base, range(10, 1, -1))
    d2 = _dv(base + [d1], range(11, 1, -1))
    n = "".join(map(str, base + [d1, d2]))
    return f"{n[:3]}.{n[3:6]}.{n[6:9]}-{n[9:]}"


# ------------------------------------------------------------------
# Cadastros fictícios
# ------------------------------------------------------------------
# (nome, "CPF" | "CNPJ")
TITULARES = [
    ("Fazenda Santa Luzia - Antônio Carlos Ribeiro", "CPF"),
    ("Fazenda Rio Claro Agropecuária Ltda", "CNPJ"),
    ("Fazenda Três Irmãos - Maria Aparecida Souza", "CPF"),
    ("Sítio Bela Vista - José Ferreira Lima", "CPF"),
    ("Agropecuária Vale do Paranaíba Ltda", "CNPJ"),
]

# chave -> (razão social, tipo)
PARCEIROS = {
    "insumos": ("Agro Insumos Cerrado Ltda", "FORNECEDOR"),
    "sementes": ("Sementes Planalto Goiano Ltda", "FORNECEDOR"),
    "adubo": ("Fertilizantes Horizonte Comércio de Adubos Ltda", "FORNECEDOR"),
    "posto": ("Posto Rodovia Sudoeste Combustíveis Ltda", "FORNECEDOR"),
    "pecas": ("Tratorpeças Rio Verde Peças Agrícolas Ltda", "FORNECEDOR"),
    "oficina": ("Oficina Mecânica Agrícola São Jorge Ltda", "FORNECEDOR"),
    "racao": ("Nutrifort Rações e Suplementos Ltda", "FORNECEDOR"),
    "veterinaria": ("Clínica Veterinária Campo Forte Ltda", "FORNECEDOR"),
    "frete": ("Transportadora Grão Seguro Ltda", "FORNECEDOR"),
    "irrigacao": ("Irrigação Sudoeste Equipamentos Ltda", "FORNECEDOR"),
    "cerealista": ("Cerealista Sudoeste Goiano Ltda", "CLIENTE"),
    "cooperativa": ("Cooperativa Agroindustrial Cerrado Unido", "CLIENTE"),
    "frigorifico": ("Frigorífico Boi Nobre Ltda", "CLIENTE"),
    "laticinio": ("Laticínios Vale do Leite Ltda", "CLIENTE"),
}

# (chave do parceiro, categoria, tipo da categoria, valor mín, valor máx, máx. parcelas, peso)
MODELOS_NOTA = [
    ("insumos", "Defensivos Agrícolas (Herbicidas e Fungicidas)", "DESPESA", 8000, 85000, 3, 4),
    ("sementes", "Sementes de Soja e Milho", "DESPESA", 15000, 120000, 3, 3),
    ("adubo", "Adubo e Fertilizantes", "DESPESA", 20000, 150000, 3, 4),
    ("posto", "Combustível (Óleo Diesel)", "DESPESA", 2500, 28000, 1, 5),
    ("pecas", "Peças para Trator e Máquinas Agrícolas", "DESPESA", 900, 18000, 2, 4),
    ("oficina", "Manutenção de Máquinas e Implementos", "DESPESA", 1200, 22000, 2, 3),
    ("racao", "Ração e Suplemento Mineral para Gado", "DESPESA", 3000, 35000, 2, 3),
    ("veterinaria", "Serviços Veterinários e Vacinas", "DESPESA", 600, 9000, 1, 2),
    ("frete", "Frete e Transporte de Grãos", "DESPESA", 2000, 25000, 1, 2),
    ("irrigacao", "Equipamentos de Irrigação", "DESPESA", 10000, 90000, 3, 1),
    ("cerealista", "Venda de Soja em Grãos", "RECEITA", 60000, 480000, 2, 3),
    ("cooperativa", "Venda de Milho em Grãos", "RECEITA", 30000, 260000, 2, 3),
    ("frigorifico", "Venda de Gado de Corte", "RECEITA", 40000, 320000, 2, 2),
    ("laticinio", "Venda de Leite", "RECEITA", 8000, 45000, 1, 2),
]

DATA_INICIO = date(2026, 1, 5)
DATA_FIM = date(2026, 11, 20)


def _get_or_create_titular(session, nome, doc):
    t = session.exec(select(Titular).where(Titular.cpf_cnpj == doc)).first()
    if not t:
        t = Titular(nome=nome, cpf_cnpj=doc, status=STATUS_ATIVO)
        session.add(t)
        session.flush()
    return t


def _get_or_create_parceiro(session, nome, doc, tipo):
    p = session.exec(select(Parceiro).where(Parceiro.cnpj_cpf == doc)).first()
    if not p:
        p = Parceiro(nome_razao=nome, cnpj_cpf=doc, tipo=tipo, status=STATUS_ATIVO)
        session.add(p)
        session.flush()
    return p


def _get_or_create_categoria(session, nome, tipo):
    for c in session.exec(select(Categoria)).all():
        if c.nome.strip().lower() == nome.strip().lower():
            return c
    c = Categoria(nome=nome, tipo=tipo, status=STATUS_ATIVO)
    session.add(c)
    session.flush()
    return c


def gerar_notas():
    """Gera a lista (determinística) de notas fictícias, sem tocar no banco."""
    rng = random.Random(SEMENTE)

    titulares = [(nome, gerar_cpf(rng) if kind == "CPF" else gerar_cnpj(rng)) for nome, kind in TITULARES]
    parceiros = {k: (nome, gerar_cnpj(rng), tipo) for k, (nome, tipo) in PARCEIROS.items()}

    pesos = [m[-1] for m in MODELOS_NOTA]
    dias = (DATA_FIM - DATA_INICIO).days
    notas = []
    # Garante pelo menos uma nota de cada tipo; o restante é sorteado pelo peso
    sorteio = list(MODELOS_NOTA) + rng.choices(MODELOS_NOTA, weights=pesos, k=QTD_NOTAS - len(MODELOS_NOTA))
    # Números de NF-e únicos (o nome do PDF identifica a nota no seed)
    numeros_nf = rng.sample(range(1000, 100000), QTD_NOTAS)
    for idx, modelo in enumerate(sorteio):
        chave, cat_nome, cat_tipo, vmin, vmax, max_parc, _ = modelo
        titular = rng.choice(titulares)
        emissao = DATA_INICIO + timedelta(days=rng.randint(0, dias))
        valor = round(rng.uniform(vmin, vmax), 2)
        qtd_parc = rng.randint(1, max_parc)
        numero_nf = numeros_nf[idx]
        parceiro = parceiros[chave]

        # Divide o valor em parcelas de 30 em 30 dias; a última absorve os centavos
        base = round(valor / qtd_parc, 2)
        parcelas = []
        for n in range(1, qtd_parc + 1):
            v = base if n < qtd_parc else round(valor - base * (qtd_parc - 1), 2)
            parcelas.append((n, emissao + timedelta(days=30 * n), v))

        notas.append({
            "arquivo": f"NF-e {numero_nf:06d} - {parceiro[0]}.pdf",
            "titular": titular,
            "parceiro": parceiro,
            "categoria": (cat_nome, cat_tipo),
            "tipo": "ARECEBER" if cat_tipo == "RECEITA" else "APAGAR",
            "emissao": emissao,
            "valor": valor,
            "parcelas": parcelas,
        })
    # Grava em ordem cronológica (IDs crescentes acompanham a data de emissão)
    notas.sort(key=lambda n: n["emissao"])
    return notas


def semear(session, notas, hoje):
    criadas = ignoradas = 0
    for nota in notas:
        existe = session.exec(select(DocumentoPDF).where(DocumentoPDF.nome_arquivo == nota["arquivo"])).first()
        if existe:
            ignoradas += 1
            continue

        titular = _get_or_create_titular(session, *nota["titular"])
        parceiro = _get_or_create_parceiro(session, *nota["parceiro"])
        categoria = _get_or_create_categoria(session, *nota["categoria"])

        doc = DocumentoPDF(nome_arquivo=nota["arquivo"], status_ocr="Aprovado")
        session.add(doc)
        session.flush()

        registro = RegistroFinanceiro(
            valor_total=nota["valor"],
            data_emissao=nota["emissao"],
            tipo=nota["tipo"],
            titular_id=titular.id,
            parceiro_id=parceiro.id,
            categoria_id=categoria.id,
            pdf_id=doc.id,
            status=STATUS_ATIVO,
        )
        session.add(registro)
        session.flush()
        session.add(RegistroCategoria(registro_id=registro.id, categoria_id=categoria.id))

        for numero, vencimento, valor in nota["parcelas"]:
            liquidada = vencimento < hoje
            parcela = Parcela(
                numero_parcela=numero,
                data_vencimento=vencimento,
                valor_parcela=valor,
                status="Liquidada" if liquidada else "Pendente",
                registro_id=registro.id,
            )
            session.add(parcela)
            session.flush()
            if liquidada:
                session.add(DepositoBaixa(
                    data_deposito=vencimento,
                    valor_depositado=valor,
                    comprovante=f"Comprovante PIX - {nota['arquivo'].replace('.pdf', '')} - parcela {numero}",
                    parcela_id=parcela.id,
                ))
        criadas += 1
    return criadas, ignoradas


def main():
    parser = argparse.ArgumentParser(description="Seed de notas fiscais fictícias de fazendas")
    parser.add_argument("--dry-run", action="store_true", help="Só lista as notas, não grava no banco")
    args = parser.parse_args()

    notas = gerar_notas()

    if args.dry_run:
        for n in notas:
            print(f"{n['emissao']}  {n['tipo']:8}  R$ {n['valor']:>12,.2f}  {len(n['parcelas'])}x  "
                  f"{n['titular'][0]}  <-  {n['parceiro'][0]}  [{n['categoria'][0]}]")
        print(f"\n{len(notas)} notas (dry-run, nada gravado)")
        return

    load_dotenv(ROOT / ".env")
    url = os.getenv("DATABASE_URL")
    if not url:
        sys.exit("DATABASE_URL não definida (ambiente ou .env).")
    # Mesmo banco da produção (Render): só aceita PostgreSQL
    if url.startswith("postgres://"):
        url = url.replace("postgres://", "postgresql+psycopg2://", 1)
    elif url.startswith("postgresql://"):
        url = url.replace("postgresql://", "postgresql+psycopg2://", 1)
    if not url.startswith("postgresql"):
        sys.exit("DATABASE_URL precisa apontar para um PostgreSQL (postgres:// ou postgresql://).")

    engine = create_engine(url)
    SQLModel.metadata.create_all(engine)  # só cria tabelas que ainda não existem

    with Session(engine) as session:
        try:
            criadas, ignoradas = semear(session, notas, hoje=date.today())
            session.commit()
        except Exception:
            session.rollback()
            raise
    print(f"Seed concluído: {criadas} notas criadas, {ignoradas} já existiam.")


if __name__ == "__main__":
    main()
