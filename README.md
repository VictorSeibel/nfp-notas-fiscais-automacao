# Automação de Cadastro de Notas Fiscais — Nota Fiscal Paulista

Script em Python que automatiza o preenchimento de chaves de acesso de notas fiscais (extraídas de QR Codes) no site da [Nota Fiscal Paulista](https://www.nfp.fazenda.sp.gov.br), para entidades filantrópicas cadastradas no programa de doação de créditos.

## Contexto

Entidades filantrópicas cadastradas no programa da Nota Fiscal Paulista recebem créditos de doadores e precisam cadastrar manualmente cada nota fiscal recebida, uma a uma, digitando a chave de acesso de 44 dígitos. Para uma entidade que recebe um volume alto de doações, isso é um processo repetitivo e demorado quando feito manualmente. Este script automatiza esse cadastro em lote, a partir de um CSV com os QR Codes já lidos.

## Como funciona

1. Lê um CSV contendo os QR Codes das notas fiscais e extrai automaticamente as chaves de 44 dígitos via regex.
2. Compara com um log de execuções anteriores para não reprocessar notas já cadastradas.
3. Abre uma janela do Chrome para o usuário fazer login e resolver o captcha manualmente (etapa que não pode ser automatizada, por design do próprio site).
4. Conecta o Playwright a essa mesma janela (via Chrome DevTools Protocol) e preenche cada chave, uma por uma, tratando os diferentes retornos possíveis do site (sucesso, nota já existente, prazo de cadastro excedido).
5. Registra o resultado de cada nota em um log (`log.csv`), com retomada automática em caso de interrupção.

## Desafio técnico interessante

O site utiliza verificações anti-automação que travam o captcha caso o Playwright já esteja controlando a aba no momento do login. A solução foi abrir o Chrome via `subprocess` (sem as flags de automação do `playwright.launch()`), deixar o login e o captcha serem resolvidos manualmente pelo usuário, e só então conectar o Playwright à sessão já autenticada via CDP (`connect_over_cdp`) — reaproveitando a mesma aba, sem abrir uma nova.

Os localizadores de elementos também têm fallback: tentam primeiro o XPath exato mapeado na tela, e caem para uma busca por texto/label se a estrutura da página mudar.

## Como rodar

```bash
pip install -r requirements.txt
playwright install chromium

# Configure o nome da entidade (precisa bater exatamente com o cadastro no site)
export NFP_ENTIDADE="NOME DA SUA ENTIDADE"   # Mac/Linux
# $env:NFP_ENTIDADE = "NOME DA SUA ENTIDADE" # Windows PowerShell

python automacao.py
```

O script pede o CSV de entrada (ou detecta automaticamente se houver só um `.csv` na pasta). Um exemplo do formato esperado está em `exemplo_qrcodes.csv`.

## Limitações conhecidas

- Login e captcha são sempre manuais — não é possível (nem desejável) automatizar essa parte.
- Os XPaths de fallback dependem da estrutura atual da tela do site; uma mudança de layout no NFP pode exigir ajustes.
- Testado apenas na tela "Entidade — Cadastro de Notas" do portal da Nota Fiscal Paulista.
