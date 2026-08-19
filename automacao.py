import re
import os
import csv
import shutil
import subprocess
import sys
import time
import urllib.request
from datetime import datetime

import pandas as pd
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError

# =========================================================
# CONFIGURAÇÕES
# =========================================================
URL = "https://www.nfp.fazenda.sp.gov.br/EntidadesFilantropicas/ListagemNotaEntidade.aspx"
LOG_SAIDA = "log.csv"
PASTA_ERROS = "erros_screenshots"

# Nome exato da entidade cadastrada no site (precisa bater com o texto do
# combo "Entidade (Doação)" na tela de Cadastro de Notas). Não é hardcoded
# aqui de propósito — configure via variável de ambiente antes de rodar:
#   Windows (PowerShell): $env:NFP_ENTIDADE = "NOME DA SUA ENTIDADE"
#   Mac/Linux:             export NFP_ENTIDADE="NOME DA SUA ENTIDADE"
ENTIDADE = os.environ.get("NFP_ENTIDADE")
if not ENTIDADE:
    raise SystemExit(
        "Defina a variável de ambiente NFP_ENTIDADE com o nome exato da "
        "entidade cadastrada no site antes de rodar o script."
    )

MAX_TENTATIVAS = 3            # tentativas por chave em caso de timeout
TIMEOUT_RESPOSTA_MS = 8000    # tempo máximo esperando a resposta do site após "Salvar Nota"
PAUSA_ENTRE_NOTAS_MS = 500    # pequena pausa de cortesia entre notas

# Perfil do Chrome aberto pela automação (quando ela mesma precisa abrir o
# Chrome). Fica salvo entre execuções, então o login tende a persistir.
PASTA_PERFIL_CHROME = os.path.join(os.path.expanduser("~"), "chrome-debug-nfp")

CDP_PORT = 9222
CDP_URL = f"http://localhost:{CDP_PORT}/json/version"

# -----------------------------------------------------------------------
# Localização do campo de Chave-de-acesso e do botão "Salvar Nota".
# Os XPaths abaixo vieram direto do DevTools na tela real (Entidade -
# Cadastro de Notas). São posicionais, então tendem a ser estáveis entre
# sessões — mas se algum dia a estrutura da página mudar (uma div a mais/
# a menos), eles podem quebrar. Por isso cada localizador tem um fallback.
# -----------------------------------------------------------------------
XPATH_CAMPO_CHAVE = "/html/body/form/div[4]/div[6]/div[2]/div[2]/fieldset/div[4]/fieldset/input"
XPATH_BOTAO_SALVAR = "/html/body/form/div[4]/div[6]/div[2]/div[3]/input[1]"
TEXTO_BOTAO_SALVAR = "Salvar Nota"

os.makedirs(PASTA_ERROS, exist_ok=True)


# =========================================================
# Escolhe o CSV de entrada: se houver só um .csv na pasta, usa ele
# direto; senão, abre uma janela para escolher (ou pede no terminal
# se não houver interface gráfica disponível).
# =========================================================
def escolher_csv_entrada():
    candidatos = [
        f
        for f in os.listdir(".")
        if f.lower().endswith(".csv") and os.path.abspath(f) != os.path.abspath(LOG_SAIDA)
    ]
    if len(candidatos) == 1:
        print(f"CSV encontrado automaticamente: {candidatos[0]}")
        return candidatos[0]

    if len(candidatos) > 1:
        print(f"Encontrei {len(candidatos)} arquivos .csv na pasta — escolha um na janela que vai abrir.")

    try:
        import tkinter as tk
        from tkinter import filedialog

        root = tk.Tk()
        root.withdraw()
        caminho = filedialog.askopenfilename(
            title="Selecione o CSV com os QR Codes das notas",
            filetypes=[("Arquivos CSV", "*.csv"), ("Todos os arquivos", "*.*")],
        )
        root.destroy()
        if caminho:
            return caminho
    except Exception:
        pass  # sem interface gráfica disponível -> cai para o input abaixo

    caminho = input("Digite o caminho completo do arquivo CSV com os QR Codes: ").strip().strip('"')
    return caminho


# =========================================================
# 1) Identifica automaticamente a coluna do QR Code / chave
# =========================================================
def identificar_coluna_e_extrair_chaves(caminho_csv):
    df = pd.read_csv(caminho_csv, dtype=str)
    # (?!\d) garante que são EXATAMENTE 44 dígitos, e não 45+ colados sem
    # separador (o que aconteceria se \d{44} sozinho pegasse só os 44 primeiros
    # de uma sequência maior por engano).
    padrao = re.compile(r"p=(\d{44})(?!\d)")

    melhor_coluna = None
    melhor_qtd = 0
    for coluna in df.columns:
        qtd = df[coluna].astype(str).str.contains(padrao, na=False).sum()
        if qtd > melhor_qtd:
            melhor_qtd = qtd
            melhor_coluna = coluna

    if melhor_coluna is None:
        # fallback: comportamento antigo, concatena a linha inteira e procura
        print("Não achei uma coluna clara com o padrão; usando a linha inteira como antes.")
        texto = df.astype(str).apply(lambda x: " ".join(x), axis=1)
        chaves = [m.group(1) for linha in texto for m in [padrao.search(linha)] if m]
    else:
        print(f"Coluna identificada automaticamente: '{melhor_coluna}' ({melhor_qtd} ocorrências)")
        chaves = [
            m.group(1)
            for valor in df[melhor_coluna].astype(str)
            for m in [padrao.search(valor)] if m
        ]

    # remove duplicadas mantendo a ordem original
    return list(dict.fromkeys(chaves))


# =========================================================
# 2) Carrega o log anterior para pular notas já processadas
# =========================================================
def carregar_chaves_ja_processadas(caminho_log):
    if not os.path.exists(caminho_log):
        return set()
    try:
        df_log = pd.read_csv(caminho_log, dtype=str)
    except pd.errors.EmptyDataError:
        return set()
    if "chave" not in df_log.columns or "status" not in df_log.columns:
        return set()
    # considera resolvidas as que já deram sucesso ou já existiam no sistema
    processadas = df_log[df_log["status"].isin(["SUCESSO", "JA_EXISTE"])]["chave"]
    return set(processadas.astype(str))


# =========================================================
# 3) Grava uma linha no log imediatamente (append a cada nota)
# =========================================================
def gravar_linha_log(caminho_log, linha, cabecalho):
    arquivo_novo = not os.path.exists(caminho_log)
    with open(caminho_log, "a", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=cabecalho)
        if arquivo_novo:
            writer.writeheader()
        writer.writerow(linha)


# =========================================================
# Localizadores resilientes (tentam o caminho exato primeiro,
# caem para uma alternativa baseada em texto/label se não achar)
# =========================================================
def localizar_campo_chave(page):
    candidatos = [
        lambda: page.locator(f"xpath={XPATH_CAMPO_CHAVE}"),
        lambda: page.get_by_label("Chave-de-acesso"),
        lambda: page.locator(
            "xpath=//*[contains(text(), 'Chave-de-acesso')]/following::input[1]"
        ),
    ]
    for tentar in candidatos:
        try:
            loc = tentar()
            if loc.count() > 0:
                return loc.first
        except Exception:
            continue
    raise RuntimeError(
        "Não consegui localizar o campo de Chave-de-acesso. "
        "Confira se a tela aberta é 'Entidade - Cadastro de Notas'."
    )


def localizar_botao_salvar(page):
    candidatos = [
        lambda: page.locator(f"xpath={XPATH_BOTAO_SALVAR}"),
        lambda: page.get_by_role("button", name=TEXTO_BOTAO_SALVAR),
        lambda: page.locator(f"input[value='{TEXTO_BOTAO_SALVAR}']"),
    ]
    for tentar in candidatos:
        try:
            loc = tentar()
            if loc.count() > 0:
                return loc.first
        except Exception:
            continue
    raise RuntimeError("Não consegui localizar o botão 'Salvar Nota'.")


# =========================================================
# Verifica se a página atual é mesmo a tela certa antes de começar
# =========================================================
def pagina_esta_correta(page):
    try:
        return localizar_campo_chave(page).count() > 0
    except Exception:
        return False


# =========================================================
# Garante que exista um Chrome aberto com a porta de depuração ligada
# (--remote-debugging-port). Se já existir, usa ele. Se não, tenta achar
# o Chrome instalado na máquina e abrir sozinho, esperando ele responder
# antes de seguir. Importante: abrimos o Chrome assim (via subprocess,
# só com a porta de depuração) e não com o Playwright "launch()", porque
# o Playwright adiciona flags de automação que fazem o navegador.webdriver
# ficar true — e o gov.br parece usar isso pra forçar login/captcha de
# novo. Abrindo o chrome.exe direto, sem essas flags, ele passa como um
# Chrome normal.
# =========================================================
def cdp_disponivel():
    try:
        urllib.request.urlopen(CDP_URL, timeout=1)
        return True
    except Exception:
        return False


def localizar_chrome():
    if sys.platform.startswith("win"):
        candidatos = [
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        ]
        for caminho in candidatos:
            if os.path.exists(caminho):
                return caminho
    elif sys.platform == "darwin":
        caminho = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
        if os.path.exists(caminho):
            return caminho
    else:
        for nome in ("google-chrome", "google-chrome-stable", "chromium-browser", "chromium"):
            caminho = shutil.which(nome)
            if caminho:
                return caminho
    return None


def abrir_chrome_com_depuracao():
    caminho_chrome = localizar_chrome()
    if not caminho_chrome:
        print(
            "\nNão encontrei o Chrome instalado nos caminhos padrão desta máquina.\n"
            "Abra o Chrome manualmente com depuração habilitada e rode o script de novo:\n"
            f'  "{{caminho do chrome.exe}}" --remote-debugging-port={CDP_PORT} '
            f'--user-data-dir="{PASTA_PERFIL_CHROME}"\n'
            "Ou instale o Chrome em: https://www.google.com/chrome/"
        )
        return False

    print(f"Abrindo o Chrome com depuração na porta {CDP_PORT}...")
    subprocess.Popen([
        caminho_chrome,
        f"--remote-debugging-port={CDP_PORT}",
        f"--user-data-dir={PASTA_PERFIL_CHROME}",
    ])

    for _ in range(20):  # espera até ~10s o Chrome subir e responder
        if cdp_disponivel():
            return True
        time.sleep(0.5)
    return False


def garantir_chrome_com_depuracao():
    if cdp_disponivel():
        print("Chrome já está aberto com depuração habilitada — usando essa janela.")
        return True
    return abrir_chrome_com_depuracao()


# =========================================================
# Quando o site "cai" pra página inicial no meio do processo, este
# fluxo refaz o caminho até a tela de Cadastro de Notas:
# Entidades -> Cadastramento de cupons -> Prosseguir -> seleciona
# entidade -> Nova nota -> fecha aviso.
# =========================================================
def voltar_para_tela_cadastro(page):
    print("  Caiu na página inicial. Refazendo o caminho até a tela de cadastro...")

    # "Entidades" é um menu que abre submenu no hover, por isso passamos o
    # mouse em cima antes de clicar no item "Cadastramento de cupons".
    menu_entidades = page.locator(
        "xpath=/html/body/form/div[4]/div[4]/div[1]/ul/li[4]/a"
    )
    menu_entidades.hover()
    page.wait_for_timeout(500)

    page.locator(
        "xpath=/html/body/form/div[4]/div[4]/div[1]/ul/li[4]/ul/li[3]/a"
    ).click()
    page.wait_for_timeout(1000)

    page.locator(
        "xpath=/html/body/form/table[2]/tbody/tr/td[2]/div/table/tbody/tr/td[2]/table/tbody/tr[2]/td[2]/table/tbody/tr/td/input[1]"
    ).click()
    page.wait_for_timeout(1000)

    page.locator(
        "xpath=/html/body/form/table[2]/tbody/tr/td[2]/div/table/tbody/tr/td[2]/table/tbody/tr[2]/td[2]/table[1]/tbody/tr[1]/td[2]/select"
    ).select_option(label=ENTIDADE)
    page.wait_for_timeout(500)

    page.locator(
        "xpath=/html/body/form/table[2]/tbody/tr/td[2]/div/table/tbody/tr/td[2]/table/tbody/tr[2]/td[2]/table[2]/tbody/tr/td/input"
    ).click()
    page.wait_for_timeout(1000)

    try:
        page.locator("xpath=/html/body/div[4]/div[1]/a").click(timeout=3000)
    except Exception:
        pass
    page.wait_for_timeout(500)


# =========================================================
# 4) Processa uma chave, com retry em caso de timeout
# =========================================================
def processar_chave(page, chave, estado_dialog, tentativa_max=MAX_TENTATIVAS):
    for tentativa in range(1, tentativa_max + 1):
        estado_dialog["texto"] = None
        try:
            # Se a página caiu pra tela inicial (acontece de vez em quando),
            # refaz o caminho antes de tentar preencher.
            if not pagina_esta_correta(page):
                voltar_para_tela_cadastro(page)

            campo = localizar_campo_chave(page)
            campo.click()
            campo.fill("")
            campo.fill(chave)

            botao = localizar_botao_salvar(page)
            botao.click()

            # Espera pela resposta do site. Ela pode vir de duas formas:
            # (a) um alerta nativo do navegador (capturado pelo listener de
            #     dialog registrado no main, guardado em estado_dialog), ou
            # (b) um texto que aparece na própria página (ex: "já existe").
            try:
                page.wait_for_function(
                    """() => {
                        const t = document.body.innerText.toLowerCase();
                        return t.includes('sucesso')
                            || t.includes('já existe')
                            || t.includes('erro')
                            || t.includes('excedeu o prazo');
                    }""",
                    timeout=TIMEOUT_RESPOSTA_MS,
                )
            except PlaywrightTimeoutError:
                # Se o texto da página não mudou, mas um dialog nativo já foi
                # capturado, seguimos em frente usando o texto do dialog.
                if estado_dialog["texto"] is None:
                    raise

            texto_dialog = (estado_dialog["texto"] or "").lower()
            texto_pagina = page.locator("body").inner_text().lower()
            msg_prazo = "a data da nota excedeu o prazo máximo para cadastro."

            if msg_prazo in texto_dialog or msg_prazo in texto_pagina:
                # Erro permanente (prazo de cadastro vencido) — não adianta
                # tentar de novo a mesma chave, registra e segue pra próxima.
                return "ERRO", "prazo_excedido"
            elif "já existe" in texto_dialog or "já existe" in texto_pagina:
                return "JA_EXISTE", None
            elif "sucesso" in texto_dialog or "sucesso" in texto_pagina:
                return "SUCESSO", None
            else:
                # Qualquer outra coisa — incluindo um "erro" genérico ou um
                # texto totalmente não reconhecido — é tratada como resposta
                # incerta: tenta de novo, só desiste depois de esgotar as
                # tentativas. Só os 3 status acima são definitivos.
                print(
                    f"  resposta não reconhecida na tentativa {tentativa}/{tentativa_max} para {chave}"
                )
                if tentativa == tentativa_max:
                    return "ERRO", "resposta_nao_reconhecida"
                page.wait_for_timeout(1500)
                continue

        except PlaywrightTimeoutError:
            print(f"  timeout na tentativa {tentativa}/{tentativa_max} para {chave}")
            if tentativa == tentativa_max:
                return "ERRO", "timeout"
            page.wait_for_timeout(1500)  # pequena pausa antes de tentar de novo

    return "ERRO", "tentativas_esgotadas"


# =========================================================
# EXECUÇÃO PRINCIPAL
# =========================================================
def main():
    caminho_csv = escolher_csv_entrada()
    chaves = identificar_coluna_e_extrair_chaves(caminho_csv)
    print(f"{len(chaves)} chaves encontradas no CSV")

    ja_processadas = carregar_chaves_ja_processadas(LOG_SAIDA)
    pendentes = [c for c in chaves if c not in ja_processadas]
    print(f"{len(ja_processadas)} já processadas anteriormente (puladas)")
    print(f"{len(pendentes)} chaves pendentes para envio")

    if not pendentes:
        print("Nada a fazer. Fim!")
        return

    cabecalho_log = ["chave", "status", "detalhe", "data_hora"]

    with sync_playwright() as p:
        # Abre o Chrome com depuração habilitada, se ainda não estiver aberto
        # assim (mas SEM conectar o Playwright ainda).
        if not garantir_chrome_com_depuracao():
            print(
                "\nNão consegui abrir/conectar ao Chrome com depuração habilitada. "
                "Resolva o problema acima e rode o script de novo."
            )
            return

        # IMPORTANTE: o login e o captcha precisam ser feitos AGORA, com o
        # Playwright ainda sem conectar nesse Chrome. Conectar antes do login
        # terminar faz o gov.br travar no captcha (ele detecta a conexão via
        # protocolo de depuração/CDP).
        input(
            "\nUma janela do Chrome foi aberta (ou já estava aberta). Faça login, "
            "resolva o captcha e navegue até a tela 'Entidade - Cadastro de "
            f"Notas' (com o campo Chave-de-acesso e o botão '{TEXTO_BOTAO_SALVAR}', "
            f"entidade '{ENTIDADE}' já selecionada).\n"
            "Quando estiver pronto, pressione ENTER aqui..."
        )

        browser = p.chromium.connect_over_cdp(f"http://localhost:{CDP_PORT}")
        context = browser.contexts[0]

        print(f"\n[diagnóstico] contexts encontrados: {len(browser.contexts)}")
        for i, ctx in enumerate(browser.contexts):
            print(f"[diagnóstico] context {i}: {len(ctx.pages)} aba(s)")
            for j, pg in enumerate(ctx.pages):
                try:
                    achou = pagina_esta_correta(pg)
                except Exception as e:
                    achou = f"erro: {e}"
                print(f"[diagnóstico]   aba {j}: url={pg.url!r} campo_encontrado={achou}")

        # Em vez de confiar só na URL (pode haver mais de uma aba do site
        # aberta, de sessões/testes anteriores), testa cada aba aberta e usa
        # a primeira em que o campo Chave-de-acesso realmente aparece.
        page = None
        for candidata in context.pages:
            if pagina_esta_correta(candidata):
                page = candidata
                break

        if page is None:
            print(
                "\nNão encontrei nenhuma aba aberta na tela 'Entidade - Cadastro "
                "de Notas' com o campo Chave-de-acesso visível. Verifique se a "
                "tela está mesmo aberta e correta, feche abas antigas do site se "
                "houver várias, e rode o script de novo."
            )
            return

        # Captura qualquer alerta nativo do navegador (alert/confirm) para não
        # travar a automação e para poder ler o texto de sucesso/erro nele.
        estado_dialog = {"texto": None}

        def ao_aparecer_dialog(dialog):
            estado_dialog["texto"] = dialog.message
            dialog.accept()

        page.on("dialog", ao_aparecer_dialog)

        total = len(pendentes)
        for i, chave in enumerate(pendentes, start=1):
            print(f"[{i}/{total}] {chave}")
            status, detalhe = processar_chave(page, chave, estado_dialog)
            print(f"  -> {status}" + (f" ({detalhe})" if detalhe else ""))

            if status == "ERRO":
                caminho_print = os.path.join(
                    PASTA_ERROS,
                    f"{chave}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.png",
                )
                try:
                    page.screenshot(path=caminho_print, full_page=True)
                    print(f"  screenshot salvo em {caminho_print}")
                except Exception as e:
                    print(f"  não foi possível salvar screenshot: {e}")

            # grava imediatamente -> se cair a internet no meio, nada se perde
            gravar_linha_log(
                LOG_SAIDA,
                {
                    "chave": chave,
                    "status": status,
                    "detalhe": detalhe or "",
                    "data_hora": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                },
                cabecalho_log,
            )

            page.wait_for_timeout(PAUSA_ENTRE_NOTAS_MS)

        print("Fim!")
        page.close()


if __name__ == "__main__":
    main()