# Como contribuir

Obrigada pelo interesse! O Render farm é um projeto pessoal de portfólio, mas ideias e correções são bem-vindas.

## Rodando localmente

```bash
pip install -r requirements.txt -r requirements-dev.txt
pytest -q
```

## Regras

- **Só dados fictícios.** Nada de dados reais de pessoas, empresas ou clientes em issues, testes ou capturas de tela.
- Mexeu no agendador? Escreva um teste com o relógio falso mostrando o caso novo.
- O worker usa só a biblioteca padrão do Python; não adicione dependências a ele.
- Commits pequenos, com mensagem dizendo o que muda.
- Texto da interface e da documentação em português do Brasil, curto e direto.
