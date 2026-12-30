"""Cria e tira pessoas da farm: python -m coordinator.pessoas --data dados criar "Ana" """
import argparse
import os
import sys
import time

from .scheduler import Farm, NotFound

def main(args: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description="Pessoas que usam a farm")
    p.add_argument("--data", default="dados", help="a mesma pasta do coordenador")
    c = p.add_subparsers(dest="comando", required=True)
    criar = c.add_parser("criar", help="cria uma pessoa e mostra o token dela uma vez")
    criar.add_argument("nome")
    criar.add_argument("--admin", action="store_true", help="vê e mexe nos trabalhos de todo mundo")
    c.add_parser("tirar", help="a pessoa sai na hora; os trabalhos dela continuam").add_argument("nome")
    c.add_parser("listar")
    a = p.parse_args(args)
    banco = os.path.join(a.data, "farm.db")
    os.makedirs(a.data, exist_ok=True)
    farm = Farm(banco)
    try:
        if a.comando == "criar":
            print(farm.criar_pessoa(a.nome, a.admin))
        elif a.comando == "tirar":
            farm.tirar_pessoa(a.nome)
        else:
            for x in farm.pessoas():
                print(f"{x['nome']}{' (administra)' if x['admin'] else ''}, desde {time.strftime('%d/%m/%Y', time.localtime(x['criada_em']))}")
    except NotFound:
        sys.exit("não conheço essa pessoa")
    except ValueError as e:
        sys.exit(str(e))

if __name__ == "__main__":
    main()
