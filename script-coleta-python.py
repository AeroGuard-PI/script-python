import os
import socket
import platform
import time
import psutil as p
from datetime import datetime, timezone
from pathlib import Path
import re
import signal
import sys
import mysql.connector as mysql
from dotenv import load_dotenv
import threading
from tabulate import tabulate
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

load_dotenv(os.getenv("AEROGUARD_ENV", Path(__file__).resolve().parent / ".env"), interpolate=False)

# configuracao do slack
slack_token = os.getenv("SLACK_BOT_TOKEN", "").strip()
slack_canal = os.getenv("SLACK_CHANNEL", "#alertas-criticos").strip()
slack_client = WebClient(token=slack_token) if slack_token else None

def enviar_alerta_slack(componente, valor, status, limite_alerta, limite_critico, maquina_id, hostname=None, titulo="ALERTA DE MONITORAMENTO", canal=None):
    if not slack_client:
        return
    alvo = f"{hostname} (Máquina {maquina_id})" if hostname else f"Máquina {maquina_id}"
    if status == "NORMALIZADO":
        aviso = f":white_check_mark: O componente {componente} voltou ao normal (abaixo de {limite_alerta}%)."
    else:
        aviso = f":warning: O componente {componente} ultrapassou o limite de atenção {limite_alerta}%. Pedimos que acompanhe a situação e tome a melhor decisão"
    texto = (
        f"---------------------------------------------------------------------------------------------------------------------------------------\n\n\n\n"
        f"*{titulo}*\n\n"
        f"*{alvo}:*\n"
        f"*Métrica:* {componente}\n"
        f"*Valor atual:* {valor:.1f}%\n"
        f"*Status:* {status}\n\n"
        f"{aviso}\n\n\n\n\u200b"
    )

    try:
        slack_client.chat_postMessage(channel=canal or slack_canal, text=texto)
    except SlackApiError as erro:
        print(f"Erro Slack: {erro.response['error']}", flush=True)


estado_slack = {}


def obter_config_slack(cursor, empresa_id):
    config = {
        "ativo": True,
        "canal": slack_canal,
        "modo": "CONFIGURADO",
        "nivel_minimo": "ALERTA",
        "cooldown_min": 60,
    }
    if not empresa_id:
        return config
    try:
        cursor.execute(
            "SELECT ativo, canal, modo, nivel_minimo, cooldown_min FROM configuracao_slack WHERE empresa_id = %s LIMIT 1",
            (empresa_id,),
        )
        linha = cursor.fetchone()
    except mysql.Error:
        return config
    if not linha:
        return config

    config["ativo"] = bool(linha[0])
    if linha[1]:
        config["canal"] = linha[1]
    if linha[2]:
        config["modo"] = linha[2]
    if linha[3]:
        config["nivel_minimo"] = linha[3]
    if linha[4] is not None:
        config["cooldown_min"] = int(linha[4])
    return config


def notificar_slack(config, nome, chave, valor, status, limite_alerta, limite_critico, maquina_id, hostname=None):
    if not config["ativo"] or not slack_client:
        return

    canal = config["canal"] or slack_canal

    if config["modo"] == "TUDO":
        if status != "NORMAL":
            enviar_alerta_slack(nome, valor, status, limite_alerta, limite_critico, maquina_id, hostname, canal=canal)
        return

    if status == "ALERTA (PICO EM OBSERVAÇÃO)":
        return

    anterior = estado_slack.get(chave)
    if anterior is None:
        anterior = {"status": "NORMAL", "ultimo_envio": 0.0}

    if status == "NORMAL":
        if anterior["status"] != "NORMAL":
            enviar_alerta_slack(
                nome, valor, "NORMALIZADO", limite_alerta, limite_critico,
                maquina_id, hostname, "MONITORAMENTO NORMALIZADO", canal=canal
            )
        estado_slack[chave] = {"status": "NORMAL", "ultimo_envio": 0.0}
        return

    if config["nivel_minimo"] == "CRITICO" and status == "ALERTA":
        return

    agora = time.monotonic()
    mudou = status != anterior["status"]
    passou_cooldown = False
    if config["cooldown_min"] > 0:
        passou_cooldown = (agora - anterior["ultimo_envio"]) >= (config["cooldown_min"] * 60)

    if not mudou and not passou_cooldown:
        return

    if status == "CRÍTICO":
        titulo = "ALERTA CRÍTICO"
    elif mudou:
        titulo = "ALERTA DE MONITORAMENTO"
    else:
        titulo = "LEMBRETE DE MONITORAMENTO"

    enviar_alerta_slack(nome, valor, status, limite_alerta, limite_critico, maquina_id, hostname, titulo, canal=canal)
    estado_slack[chave] = {"status": status, "ultimo_envio": agora}

HOST_ROOT = Path(os.getenv("HOST_ROOT", "/"))
if HOST_ROOT != Path("/"):
    p.PROCFS_PATH = str(HOST_ROOT / "proc")

def variavel(nome):
    valor = os.getenv(nome, "")
    if not valor.strip():
        raise ValueError(f"Preencha {nome}.")
    return valor



def normalizar_mac(mac):
    texto = mac.strip().replace(":", "").replace("-", "").lower()
    if not re.fullmatch(r"[0-9a-f]{12}", texto) or texto in ("000000000000", "ffffffffffff"):
        raise ValueError("MAC_ADDRESS inválido.")
    return ":".join(texto[i:i + 2] for i in range(0, 12, 2))



def mac_da_maquina():
    mac = normalizar_mac(variavel("MAC_ADDRESS"))
    for enderecos in p.net_if_addrs().values():
        for endereco in enderecos:
            if endereco.family == p.AF_LINK:
                try:
                    if normalizar_mac(endereco.address) == mac:
                        return mac
                except ValueError:
                    pass
    raise ValueError("O MAC configurado não foi encontrado nesta máquina.")



def cnpj_da_empresa():
    cnpj = variavel("EMPRESA_CNPJ").strip()
    if not re.fullmatch(r"[0-9]{14}", cnpj):
        raise ValueError("EMPRESA_CNPJ deve conter 14 dígitos, sem pontuação.")
    return cnpj



def sistema_operacional():
    arquivo = HOST_ROOT / "etc/os-release"
    if arquivo.is_file():
        for linha in arquivo.read_text().splitlines():
            if linha.startswith("PRETTY_NAME="):
                return linha.split("=", 1)[1].strip('"')[:50]
    return platform.system()[:50]


def conexao_bd():
    conexao = mysql.connect(
        host=os.getenv("DB_HOST", "localhost"),
        port=int(os.getenv("DB_PORT", "3306")),
        user=variavel("DB_USER"),
        password=variavel("DB_PASSWORD"),
        database="AeroGuard",
        autocommit=False,
        connection_timeout=3,
        read_timeout=5,
        write_timeout=5
    )
    cursor = conexao.cursor()
    try:
        cursor.execute("SET time_zone = '+00:00'")
        cursor.execute("SET SESSION innodb_lock_wait_timeout = 3")
        return conexao, cursor
    except mysql.Error:
        cursor.close()
        conexao.close()
        raise


def identificacao_maquina(conexao, cursor, informacoes=None):
    mac = mac_da_maquina()
    hostname = socket.gethostname()[:50]
    sistema = sistema_operacional()
    cursor.execute("SELECT id FROM empresa WHERE cnpj = %s", (cnpj_da_empresa(),))
    empresa = cursor.fetchone()
    if empresa is None:
        raise ValueError("Empresa não cadastrada. Confira EMPRESA_CNPJ.")
    empresa_id = empresa[0]
    sql = """
        SELECT id FROM maquina
        WHERE fkEmpresa = %s
            AND LOWER(REPLACE(REPLACE(TRIM(macAddress), ':', ''), '-', '')) = %s
    """
    cursor.execute(sql, (empresa_id, mac.replace(":", "")))
    maquinas = cursor.fetchall()
    if informacoes is not None:
        informacoes["maquina_encontrada"] = bool(maquinas)
        informacoes["empresa_id"] = empresa_id
        informacoes["hostname"] = hostname
    if not maquinas:
        cursor.execute("""
            INSERT INTO maquina (hostname, so, macAddress, fkEmpresa)
            VALUES (%s, %s, %s, %s) ON DUPLICATE KEY UPDATE hostname = hostname
        """, (hostname, sistema, mac, empresa_id))
        cursor.execute(sql, (empresa_id, mac.replace(":", "")))
        maquinas = cursor.fetchall()
    if len(maquinas) != 1:
        raise ValueError("O MAC deve corresponder a um único cadastro de máquina.")
    maquina_id = maquinas[0][0]
    return maquina_id



def obter_componentes(conexao, cursor, maquina_id, informacoes=None):
    ativos = []
    for nome in ("CPU", "Memória", "Disco"):
        cursor.execute("SELECT id, nome FROM componentes WHERE nome = %s", (nome,))
        componentes = cursor.fetchall()
        if len(componentes) != 1:
            raise ValueError(f"Cadastre um único componente chamado {nome}.")
        componente_id = componentes[0][0]
        cursor.execute("""
            SELECT id, disponibilidade FROM configuracao_maquina
            WHERE maquina_captura_id = %s AND componentes_id = %s
            ORDER BY data_hora DESC, id DESC LIMIT 1
        """, (maquina_id, componente_id))
        configuracao = cursor.fetchone()
        if configuracao is not None and configuracao[1] == 1:
            ativos.append((configuracao[0], componente_id, nome))
    if informacoes is not None:
        informacoes["configuracoes_criadas"] = 0
    return ativos

controle_tempo = {}
ultima_coleta = {}
erro_coleta = None
bloqueio_coleta = threading.Lock()

def discretizar(valor, componente, limite_alerta, limite_critico):
    limites = (limite_alerta, limite_critico)
    estado = controle_tempo.get(componente)
    if estado is None or estado["limites"] != limites:
        estado = {"inicio_critico": None, "limites": limites}
        controle_tempo[componente] = estado
    if valor < limite_critico:
        estado["inicio_critico"] = None
        return "NORMAL" if valor < limite_alerta else "ALERTA"
    agora = time.monotonic()
    if estado["inicio_critico"] is None:
        estado["inicio_critico"] = agora
    if agora - estado["inicio_critico"] >= 30:
        return "CRÍTICO"
    return "ALERTA (PICO EM OBSERVAÇÃO)"

        

def coletar_cpu():
    uso_cpu = p.cpu_percent(interval=0.5)
    agora = datetime.now(timezone.utc).replace(tzinfo=None)
    try:
        frequencia = p.cpu_freq(percpu=False)
    except (OSError, NotImplementedError, p.Error):
        frequencia = None
    frequencia_cpu = frequencia.current if frequencia else None

    return{
        "horario": agora,
        "uso_cpu": uso_cpu,
        "frequencia": frequencia,
        "frequencia_cpu": frequencia_cpu
    }

def coletar_memoria():
    agora = datetime.now(timezone.utc).replace(tzinfo=None)
    memoria = p.virtual_memory()
    memoria_total = memoria.total / (1024 ** 3)
    memoria_disponivel = memoria.available / (1024 ** 3)
    uso_memoria = memoria.percent
    processos_ativos = len(p.pids())

    return {
        "horario": agora,
        "memoria": memoria,
        "memoria_total": memoria_total,
        "memoria_disponivel": memoria_disponivel,
        "uso_memoria": uso_memoria,
        "processos_ativos": processos_ativos
    }

ultimo_io_disco = None

def coletar_disco():
    global ultimo_io_disco
    agora = datetime.now(timezone.utc).replace(tzinfo=None)
    caminho_disco = os.environ.get("SystemDrive", "C:") + "\\" if os.name == "nt" else str(HOST_ROOT)
    disco = p.disk_usage(caminho_disco)
    instante = time.monotonic()
    io_disco = p.disk_io_counters()
    taxa_leitura = taxa_escrita = None
    if io_disco is not None:
        atual = (io_disco.read_bytes, io_disco.write_bytes, instante)
        if ultimo_io_disco is not None:
            segundos = instante - ultimo_io_disco[2]
            if segundos > 0:
                taxa_leitura = max(0, atual[0] - ultimo_io_disco[0]) / segundos / (1024 ** 2)
                taxa_escrita = max(0, atual[1] - ultimo_io_disco[1]) / segundos / (1024 ** 2)
        ultimo_io_disco = atual

    return {
        "horario": agora,
        "uso_disco": disco.percent,
        "disco_livre": disco.free / (1024 ** 3),
        "taxa_leitura_mib_s": taxa_leitura,
        "taxa_escrita_mib_s": taxa_escrita,
        "io_disco_disponivel": io_disco is not None
    }

funcoes_coleta = {
    "cpu": coletar_cpu,
    "memoria": coletar_memoria,
    "disco": coletar_disco
}

#============== Dashboard individual ================
PASTAS_IGNORADAS = ("proc", "sys", "dev", "run")
INTERVALO_PASTAS = 60
bloqueio_disco_extra = threading.Lock()
cache_disco_atual = None
pastas_disco_pendente = None

def coletar_cache_disco():
    agora = datetime.now(timezone.utc).replace(tzinfo=None)
    if os.name != "posix":
        return {
            "horario": agora,
            "cache_disco": None
        }
    raiz_home = HOST_ROOT / Path.home().relative_to(Path("/"))
    diretorios_cache = (HOST_ROOT / "var" / "cache", raiz_home / ".cache")
    total_bytes = 0
    for diretorio in diretorios_cache:
        if not diretorio.is_dir():
            continue
        for raiz, _, arquivos in os.walk(diretorio, onerror=lambda erro: None):
            for arquivo in arquivos:
                caminho = os.path.join(raiz, arquivo)
                try:
                    total_bytes += os.path.getsize(caminho)
                except OSError:
                    pass
    return {
        "horario": agora,
        "cache_disco": total_bytes / (1024 ** 2)
    }

def coletar_pastas_raiz():
    agora = datetime.now(timezone.utc).replace(tzinfo=None)
    pastas = []
    for item in os.scandir(HOST_ROOT):
        if item.name in PASTAS_IGNORADAS or item.is_symlink() or not item.is_dir():
            continue
        total = 0
        try:
            dispositivo_raiz = os.stat(item.path).st_dev
        except OSError:
            continue
        for raiz, diretorios, arquivos in os.walk(item.path, followlinks=False):
            diretorios[:] = [nome for nome in diretorios
                              if not os.path.islink(os.path.join(raiz, nome))]
            try:
                if os.stat(raiz).st_dev != dispositivo_raiz:
                    diretorios.clear()
                    continue
            except OSError:
                diretorios.clear()
                continue
            for arquivo in arquivos:
                try:
                    caminho = os.path.join(raiz, arquivo)
                    info = os.stat(caminho, follow_symlinks=False)
                    if info.st_dev == dispositivo_raiz:
                        total += getattr(info, "st_blocks", (info.st_size + 511) // 512) * 512
                except OSError:
                    pass
        pastas.append((item.name, total / (1024 ** 2)))
    return {
        "horario": agora,
        "pastas": pastas
    }

def varredura_disco_segundo_plano(parar):
    global cache_disco_atual, pastas_disco_pendente
    ultima_varredura = 0.0
    while not parar.is_set():
        novo_cache = coletar_cache_disco()
        with bloqueio_disco_extra:
            cache_disco_atual = novo_cache

        agora = time.monotonic()
        if agora - ultima_varredura >= INTERVALO_PASTAS:
            novas_pastas = coletar_pastas_raiz()
            ultima_varredura = time.monotonic()
            with bloqueio_disco_extra:
                pastas_disco_pendente = novas_pastas

        parar.wait(10)


def capturas_extras_disco(cursor, maquina_id, componentes_ativos, leituras):
    global pastas_disco_pendente
    alvo = None
    for cfg, comp, nome in componentes_ativos:
        if nome == "Disco":
            alvo = (cfg, comp)
            break
    if alvo is None or "disco" not in leituras:
        return

    configuracao_id, componente_id = alvo
    disco = leituras["disco"]
    with bloqueio_disco_extra:
        cache = cache_disco_atual
        pastas = pastas_disco_pendente
        pastas_disco_pendente = None

    linhas = [("Disco Livre", None, round(disco["disco_livre"], 2), "GiB", disco["horario"])]
    if disco.get("io_disco_disponivel"):
        if disco.get("taxa_leitura_mib_s") is not None:
            linhas.append(("Taxa de transferência", "Leitura", round(disco["taxa_leitura_mib_s"], 3), "MiB/s", disco["horario"]))
        if disco.get("taxa_escrita_mib_s") is not None:
            linhas.append(("Taxa de transferência", "Escrita", round(disco["taxa_escrita_mib_s"], 3), "MiB/s", disco["horario"]))
    if cache is not None and cache.get("cache_disco") is not None:
        linhas.append(("Cache", "Diretórios de cache", round(cache["cache_disco"], 2), "MiB", cache["horario"]))
    if pastas is not None:
        for nome, mb in pastas["pastas"]:
            linhas.append(("Pasta", f"/{nome}"[:50], round(mb, 2), "MB", pastas["horario"]))

    valores_insert = []
    for tipo, descricao, valor, unidade, horario in linhas:
        valores_insert.append((
            descricao, tipo, valor, horario, unidade,
            maquina_id, componente_id, configuracao_id, configuracao_id
        ))

    if valores_insert:
        cursor.executemany("""
            INSERT INTO captura (descricao, tipo, valor, data_hora, unidade_medida, maquina_id,
                componentes_id, configuracao_maquina_maquina_id, configuracao_maquina_componentes_id)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
        """, valores_insert)

def capturas_alertas(cursor, conexao, maquina_id, componentes_ativos, empresa_id=None, hostname=None):
    config_slack = obter_config_slack(cursor, empresa_id)
    cursor.execute("SELECT fkEmpresa FROM maquina WHERE id = %s", (maquina_id,))
    maquina = cursor.fetchone()
    if maquina is None or (empresa_id is not None and maquina[0] != empresa_id):
        raise ValueError(f"Máquina {hostname or maquina_id} não encontrada para a empresa informada.")
    empresa_id = maquina[0]
    ativos = set()
    limites_por_configuracao = {}
    for configuracao_id, componente_id, nome in componentes_ativos:
        chave = nome.lower().replace("ó", "o")
        cursor.execute("""
            SELECT d.id, d.limite, d.nivel_alerta
            FROM discretizacao d
            JOIN configuracao_maquina cm ON cm.id = d.config_maquina_id
            JOIN maquina m ON m.id = cm.maquina_captura_id
            JOIN componentes c ON c.id = cm.componentes_id
            WHERE m.id = %s AND m.fkEmpresa = %s AND cm.id = %s
                AND cm.disponibilidade = 1 AND c.id = %s
                AND d.empresa_id = m.fkEmpresa
                AND d.nivel_alerta IN ('ALERTA', 'CRÍTICO')
        """, (maquina_id, empresa_id, configuracao_id, componente_id))
        niveis = {}
        for identificador, limite, nivel in cursor.fetchall():
            if nivel in niveis:
                raise ValueError(f"Máquina {hostname or maquina_id}, componente {nome}: há mais de um registro {nivel}.")
            niveis[nivel] = (identificador, limite)
        if set(niveis) != {"ALERTA", "CRÍTICO"}:
            faltantes = ", ".join(nivel for nivel in ("ALERTA", "CRÍTICO") if nivel not in niveis)
            raise ValueError(f"Máquina {hostname or maquina_id}, componente {nome}: configuração incompleta; falta(m) {faltantes}.")
        limite_alerta = niveis["ALERTA"][1]
        limite_critico = niveis["CRÍTICO"][1]
        if not 0 <= limite_alerta < limite_critico <= 100:
            raise ValueError(f"Máquina {hostname or maquina_id}, componente {nome}: limites inválidos; ALERTA deve ser menor que CRÍTICO e ambos entre 0 e 100.")
        limites_por_configuracao[configuracao_id] = niveis
    ativos = set()
    leituras = {}
    for configuracao_id, componente_id, nome in componentes_ativos:
        chave = nome.lower().replace("ó", "o")
        ativos.add(chave)
        niveis = limites_por_configuracao[configuracao_id]
        limite_alerta = niveis["ALERTA"][1]
        limite_critico = niveis["CRÍTICO"][1]
        dados = funcoes_coleta[chave]()
        campos = {"cpu": "uso_cpu", "memoria": "uso_memoria", "disco": "uso_disco"}
        valor = dados[campos[chave]]
        horario = dados["horario"]
        status = discretizar(valor, chave, limite_alerta, limite_critico)
        cursor.execute("""
            INSERT INTO captura (tipo, valor, data_hora, unidade_medida, maquina_id,
                componentes_id, configuracao_maquina_maquina_id, configuracao_maquina_componentes_id)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        """, (f"Uso {nome}", valor, horario, "%", maquina_id, componente_id,
              configuracao_id, configuracao_id))
        captura_id = cursor.lastrowid
        if chave == "memoria":
            for tipo, valor_memoria, unidade in (
                ("Quantidade de processos ativos", dados["processos_ativos"], "processos"),
                ("Memória RAM total", dados["memoria_total"], "GB"),
            ):
                cursor.execute("""
                    INSERT INTO captura (tipo, valor, data_hora, unidade_medida, maquina_id,
                        componentes_id, configuracao_maquina_maquina_id, configuracao_maquina_componentes_id)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                """, (tipo, valor_memoria, horario, unidade, maquina_id, componente_id,
                      configuracao_id, configuracao_id))
        if status != "NORMAL":
            nivel = "CRÍTICO" if status == "CRÍTICO" else "ALERTA"
            cursor.execute("""
                INSERT INTO historico_alerta (data_hora, maquina_captura_id,
                    componentes_captura_id, discretizacao_id)
                VALUES (%s, %s, %s, %s)
            """, (horario, captura_id, captura_id, limites_por_configuracao[configuracao_id][nivel][0]))

        notificar_slack(config_slack, nome, chave, valor, status, limite_alerta, limite_critico, maquina_id, hostname)

        leituras[chave] = dict(dados, status=status)
    for componente in list(controle_tempo):
        if componente not in ativos:
            del controle_tempo[componente]
    return leituras




def limpar_menu():
    os.system("cls" if os.name == "nt" else "clear")

def voltar():
    print()
    input("Digite ENTER para voltar ao menu...")
    limpar_menu()


def captura_continua(parar, pronto=None):
    global ultima_coleta, erro_coleta
    thread_disco = threading.Thread(target=varredura_disco_segundo_plano, args=(parar,), daemon=True)
    thread_disco.start()
    while not parar.is_set():
        inicio_ciclo = time.monotonic()
        conexao = cursor = None
        try:
            informacoes = {}
            conexao, cursor = conexao_bd()
            maquina_id = identificacao_maquina(conexao, cursor, informacoes)
            componentes = obter_componentes(conexao, cursor, maquina_id, informacoes)
            leituras = capturas_alertas(
                cursor, conexao, maquina_id, componentes,
                informacoes.get("empresa_id"), informacoes.get("hostname")
            )
            capturas_extras_disco(cursor, maquina_id, componentes, leituras)
            conexao.commit()
            with bloqueio_coleta:
                ultima_coleta = {
                    "maquina_id": maquina_id,
                    "componentes": tuple(componentes),
                    "leituras": leituras,
                    **informacoes
                }
                erro_coleta = None
            if pronto is None:
                partes = []
                for comp, campo, rotulo in (
                    ("cpu", "uso_cpu", "CPU"),
                    ("memoria", "uso_memoria", "Memória"),
                    ("disco", "uso_disco", "Disco"),
                ):
                    if comp in leituras:
                        partes.append(f"{rotulo} {leituras[comp][campo]:.1f}%")
                detalhes = ", ".join(partes) if partes else f"{len(leituras)} métricas"
                horario_fmt = datetime.now().strftime("%H:%M:%S")
                print(f"[{horario_fmt}] Capturas de hardware salvas: {detalhes}", flush=True)
        except (mysql.Error, p.Error, OSError, ValueError) as erro:
            controle_tempo.clear()
            with bloqueio_coleta:
                erro_coleta = str(erro)
            if conexao is not None:
                try:
                    conexao.rollback()
                except mysql.Error:
                    pass
            if pronto is None:
                print(f"Falha na coleta: {erro}", file=sys.stderr, flush=True)
        finally:
            if cursor is not None:
                try:
                    cursor.close()
                except mysql.Error:
                    pass
            if conexao is not None:
                try:
                    conexao.close()
                except mysql.Error:
                    pass
            if pronto is not None:
                pronto.set()
        tempo_gasto = time.monotonic() - inicio_ciclo
        tempo_espera = 5.0 - tempo_gasto
        if tempo_espera > 0:
            parar.wait(tempo_espera)


def consultar_coleta():
    with bloqueio_coleta:
        if erro_coleta is not None:
            raise ValueError(f"A última coleta falhou: {erro_coleta}")
        if not ultima_coleta:
            raise ValueError("Aguarde a primeira captura.")
        return dict(ultima_coleta, leituras={
            nome: dados.copy() for nome, dados in ultima_coleta["leituras"].items()
        })


def ultima_leitura(componente):
    dados = consultar_coleta()["leituras"].get(componente)
    if dados is None:
        raise ValueError("O componente está inativo ou ainda não tem uma captura disponível.")
    return dados


def horario_local(horario):
    return horario.replace(tzinfo=timezone.utc).astimezone().strftime("%d/%m/%Y %H:%M:%S")



def menu_principal(componentes_ativos):
    horario_atual = datetime.now().strftime("%d/%m/%Y %H:%M:%S")

    print("""
+--------------------------------------------+-----------------------------------------+
|                                  MENU PRINCIPAL                                      |
+--------------------------------------------+-----------------------------------------+
| Momento atual da consulta: {:<57} |
+--------------------------------------------+-----------------------------------------+
| 1. Informações sobre o servidor                                                      |
| 2. Consulta completa de recursos                                                     |
| 3. Consultar dados armazenados                                                       |""".format(horario_atual))
    
    opcao = 4
    for comp_id, comp_nome in componentes_ativos:
        item = f"{opcao}. Opções de {comp_nome}"
        print(f"| {item:<84} |")
        opcao += 1

    print("""| 0. Sair                                                                              |
+--------------------------------------------+-----------------------------------------+
""")
      

def informacoes_servidor():
    limpar_menu()
    hostname = socket.gethostname()[:50]
    so = platform.system()
    versao = platform.release()
    mac = mac_da_maquina()
    n_fisicos = p.cpu_count(logical=False)
    n_logicos = p.cpu_count(logical=True)

    print("""
+--------------------------------------------+-----------------------------------------+
|                             INFORMAÇÕES DO SERVIDOR                                  |
+--------------------------------------------+-----------------------------------------+
| Nome do servidor: {:<66} |
| Sistema operacional: {:<63} |
| Versão do sistema: {:<65} |
| MacAddress: {:<72} |
| Núcleos físicos: {:<67} |
| Núcleos lógicos: {:<67} |
+--------------------------------------------+-----------------------------------------+
""".format(hostname, so, versao, str(mac), str(n_fisicos), str(n_logicos)))

    voltar()


def consulta_completa(componentes_ativos):
    limpar_menu()

    coleta = consultar_coleta()
    componentes_ativos = [(comp_id, comp_nome) for _, comp_id, comp_nome in coleta["componentes"]]
    horarios = [dados["horario"] for dados in coleta["leituras"].values()]
    horarioAtual = horario_local(max(horarios)) if horarios else datetime.now().strftime("%d/%m/%Y %H:%M:%S")

    print("""
+--------------------------------------------+-----------------------------------------+
|                                CAPTURA COMPLETA                                      |
+--------------------------------------------+-----------------------------------------+
| Horário da captura: {:<64} |
+--------------------------------------------+-----------------------------------------+""".format(horarioAtual))

    for comp_id, comp_nome in componentes_ativos:
        nome_formatado = comp_nome.strip().lower().replace("é", "e").replace("ó","o")

        if nome_formatado == "cpu":
            dados_cpu = coleta["leituras"]["cpu"]
            freq = f"{dados_cpu['frequencia_cpu']:.2f} MHz" if dados_cpu["frequencia_cpu"] else "indisponivel"
            u_cpu = f"Uso de CPU: {dados_cpu['uso_cpu']:.2f}%"
            f_cpu = f"Frequência: {freq}"
            print(f"| {u_cpu:<84} |")
            print(f"| {f_cpu:<84} |")
        elif nome_formatado == "memoria":
            dados_memoria = coleta["leituras"]["memoria"]
            u_mem = f"Uso de memória: {dados_memoria['uso_memoria']:.2f}%"
            t_mem = f"Memória total: {dados_memoria['memoria_total']:.2f} GiB"
            d_mem = f"Memória disponível: {dados_memoria['memoria_disponivel']:.2f} GiB"
            print(f"| {u_mem:<84} |")
            print(f"| {t_mem:<84} |")
            print(f"| {d_mem:<84} |")
        elif nome_formatado == "disco":
            dados_disco = coleta["leituras"]["disco"]
            u_disc = f"Uso do Disco: {dados_disco['uso_disco']:.2f}%"
            print(f"| {u_disc:<84} |")

    print("+--------------------------------------------+-----------------------------------------+")
    voltar()


def consulta_banco():
    limpar_menu()
    conexao = cursor = None
    try:
        conexao, cursor = conexao_bd()
        cursor.execute("""
            SELECT c.tipo, c.valor, c.unidade_medida, c.componentes_id, c.maquina_id, m.fkEmpresa
            FROM captura c
            JOIN maquina m ON c.maquina_id = m.id
            JOIN empresa e ON m.fkEmpresa = e.id
            WHERE e.cnpj = %s
            ORDER BY c.data_hora DESC, c.id DESC LIMIT 10
        """, (cnpj_da_empresa(),))
        resultado_bd = cursor.fetchall()

        print("+----------------------------------------------------------------------------------------------+")
        print("|                                 INFORMAÇÕES DO BANCO DE DADOS                                |")
        print("+----------------------------------------------------------------------------------------------+")

        print(tabulate(
                resultado_bd,
                headers=["Tipo", "Valor", "Unidade de medida", "ID componente", "ID Servidor", "ID empresa"],
                tablefmt="grid"
            ))
    finally:
        if cursor is not None:
            cursor.close()
        if conexao is not None:
            conexao.close()
    voltar()



def menu_cpu():
    while True:
        limpar_menu()

        print("""
+--------------------------------------------+-----------------------------------------+
|                                  MENU DE CPU                                         |
+--------------------------------------------+-----------------------------------------+
| 1. Consultar uso de CPU                                                              |
| 2. Consultar núcleos lógicos e físicos                                               |
| 3. Consultar frequência de CPU                                                       |
| 0. Para retornar                                                                     |
+--------------------------------------------+-----------------------------------------+
""")

        resposta = input("Digite a opção desejada: ").strip().lower()
        if resposta == "1":
            limpar_menu()
            dados_cpu = ultima_leitura("cpu")
            horarioAtual = horario_local(dados_cpu["horario"])
            uso_cpu = dados_cpu["uso_cpu"]
            u_cpu = f"Uso de CPU: {dados_cpu['uso_cpu']:.2f}%"
            s_cpu = f"STATUS: {dados_cpu['status']}"

            print("""
+--------------------------------------------+-----------------------------------------+
|                                  USO DA CPU                                          |
+--------------------------------------------+-----------------------------------------+
| Horário da captura: {:<64} |
| {:<84} |
| {:<84} |
+--------------------------------------------+-----------------------------------------+
""".format(horarioAtual, u_cpu, s_cpu))
            voltar()
        elif resposta == "2":
            limpar_menu()
            dados_cpu = coletar_cpu()
            horarioAtual = horario_local(dados_cpu["horario"])
            n_fis = f"Núcleos físicos: {p.cpu_count(logical=False)}"
            n_log = f"Núcleos lógicos: {p.cpu_count(logical=True)}"

            print("""
+--------------------------------------------+-----------------------------------------+
|                                NÚCLEOS DA CPU                                        |
+--------------------------------------------+-----------------------------------------+
| Horário atual: {:<69} |
| {:<84} |
| {:<84} |
+--------------------------------------------+-----------------------------------------+
""".format(horarioAtual, n_fis, n_log))
            voltar()
        elif resposta == "3":
            limpar_menu()
            dados_cpu = coletar_cpu()
            horarioAtual = horario_local(dados_cpu["horario"])
            freq_txt = f"{dados_cpu['frequencia_cpu']:.2f} MHz" if dados_cpu["frequencia_cpu"] is not None else "Frequência da CPU indisponível."
            f_txt = f"Frequência: {freq_txt}"

            print("""
+--------------------------------------------+-----------------------------------------+
|                              FREQUÊNCIA DA CPU                                       |
+--------------------------------------------+-----------------------------------------+
| Horário atual: {:<69} |
| {:<84} |
+--------------------------------------------+-----------------------------------------+
""".format(horarioAtual, f_txt))
            voltar()
        elif resposta == "0":
            limpar_menu()
            break
        else:
            print("Opção inválida, tente novamente")
            time.sleep(2)


def menu_memoria():
    while True:
        limpar_menu()

        print("""
+--------------------------------------------+-----------------------------------------+
|                                MENU DE MEMÓRIA                                       |
+--------------------------------------------+-----------------------------------------+
| 1. Consultar uso de memória                                                          |
| 2. Consultar memória total e disponível                                              |
| 0. Para retornar                                                                     |
+--------------------------------------------+-----------------------------------------+
""")

        resposta = input("Digite a opção desejada: ").strip().lower()
        if resposta == "1":
            limpar_menu()
            dados_memoria = ultima_leitura("memoria")
            horarioAtual = horario_local(dados_memoria["horario"])
            uso_memoria = dados_memoria["uso_memoria"]
            u_mem = f"Uso de memória: {dados_memoria['uso_memoria']:.2f}%"
            s_mem = f"STATUS: {dados_memoria['status']}"

            print("""
+--------------------------------------------+-----------------------------------------+
|                                USO DA MEMÓRIA                                        |
+--------------------------------------------+-----------------------------------------+
| Horário da captura: {:<64} |
| {:<84} |
| {:<84} |
+--------------------------------------------+-----------------------------------------+
""".format(horarioAtual, u_mem, s_mem))
            voltar()
        elif resposta == "2":
            limpar_menu()
            dados_memoria = coletar_memoria()
            horarioAtual = horario_local(dados_memoria["horario"])
            t_mem = f"Memória total: {dados_memoria['memoria_total']:.2f} GiB"
            d_mem = f"Memória disponível: {dados_memoria['memoria_disponivel']:.2f} GiB"

            print("""
+--------------------------------------------+-----------------------------------------+
|                            CAPACIDADE DA MEMÓRIA                                     |
+--------------------------------------------+-----------------------------------------+
| Horário atual: {:<69} |
| {:<84} |
| {:<84} |
+--------------------------------------------+-----------------------------------------+
""".format(horarioAtual, t_mem, d_mem))
            voltar()
        elif resposta == "0":
            limpar_menu()
            break
        else:
            print("Opção inválida, tente novamente")
            time.sleep(2)


def menu_disco():
    while True:
        limpar_menu()

        print("""
+--------------------------------------------+-----------------------------------------+
|                                MENU DE DISCO                                         |
+--------------------------------------------+-----------------------------------------+
| 1. Consultar uso do disco principal                                                  |
| 2. Consultar espaço total e livre do disco                                           |
| 3. Consultar tamanho dos diretórios de cache                                         |
| 4. Consultar tamanho das pastas da raiz                                              |
| 5. Consultar taxa de transferência do disco                                          |
| 0. Para retornar                                                                     |
+--------------------------------------------+-----------------------------------------+
""")

        resposta = input("Digite a opção desejada: ").strip().lower()
        if resposta == "1":
            limpar_menu()
            dados_disco = ultima_leitura("disco")
            horarioAtual = horario_local(dados_disco["horario"])
            uso_disco = dados_disco["uso_disco"]
            u_disc = f"Uso do disco: {dados_disco['uso_disco']:.2f}%"
            s_disc = f"STATUS: {dados_disco['status']}"

            print("""
+--------------------------------------------+-----------------------------------------+
|                                USO DO DISCO                                          |
+--------------------------------------------+-----------------------------------------+
| Horário da captura: {:<64} |
| {:<84} |
| {:<84} |
+--------------------------------------------+-----------------------------------------+
""".format(horarioAtual, u_disc, s_disc))
            voltar()
        elif resposta == "2":
            limpar_menu()
            dados_disco = coletar_disco()
            horarioAtual = horario_local(dados_disco["horario"])

            caminho_disco = os.environ.get("SystemDrive", "C:") + "\\" if os.name == "nt" else str(HOST_ROOT)
            disco = p.disk_usage(caminho_disco)
            disco_total = disco.total / (1024 ** 3)
            disco_livre = disco.free / (1024 ** 3)
            t_disc = f"Espaço total: {disco_total:.2f} GiB"
            l_disc = f"Espaço livre: {disco_livre:.2f} GiB"

            print("""
+--------------------------------------------+-----------------------------------------+
|                               ESPAÇO DO DISCO                                        |
+--------------------------------------------+-----------------------------------------+
| Horário atual: {:<69} |
| {:<84} |
| {:<84} |
+--------------------------------------------+-----------------------------------------+
""".format(horarioAtual, t_disc, l_disc))
            voltar()
        elif resposta == "5":
            limpar_menu()
            dados_disco = ultima_leitura("disco")
            horarioAtual = horario_local(dados_disco["horario"])
            leitura = dados_disco.get("taxa_leitura_mib_s")
            escrita = dados_disco.get("taxa_escrita_mib_s")
            if not dados_disco.get("io_disco_disponivel", False):
                taxa_leitura = "Leitura: indisponível neste sistema"
                taxa_escrita = "Escrita: indisponível neste sistema"
            elif leitura is None or escrita is None:
                taxa_leitura = "Leitura: aguardando a próxima coleta"
                taxa_escrita = "Escrita: aguardando a próxima coleta"
            else:
                taxa_leitura = f"Leitura: {leitura:.2f} MiB/s"
                taxa_escrita = f"Escrita: {escrita:.2f} MiB/s"
            print("""
+--------------------------------------------+-----------------------------------------+
|                        TAXA DE TRANSFERÊNCIA DO DISCO                                |
+--------------------------------------------+-----------------------------------------+
| Horário da captura: {:<64} |
| {:<84} |
| {:<84} |
+--------------------------------------------+-----------------------------------------+
""".format(horarioAtual, taxa_leitura, taxa_escrita))
            voltar()
        elif resposta in ("3", "4"):
            limpar_menu()
            conexao = cursor = None
            try:
                conexao, cursor = conexao_bd()
                filtro_tipo = "Cache" if resposta == "3" else "Pasta"
                cursor.execute("""
                    SELECT c.tipo, c.descricao, c.valor, c.unidade_medida, c.data_hora
                    FROM captura c
                    JOIN maquina m ON c.maquina_id = m.id
                    JOIN empresa e ON m.fkEmpresa = e.id
                    WHERE e.cnpj = %s AND m.id = %s AND c.tipo = %s
                    AND c.data_hora = (
                        SELECT MAX(c2.data_hora)
                        FROM captura c2
                        WHERE c2.maquina_id = c.maquina_id AND c2.tipo = %s
                    )
                    ORDER BY c.tipo
                """, (cnpj_da_empresa(), consultar_coleta()["maquina_id"], filtro_tipo, filtro_tipo))
                resultados = cursor.fetchall()
                titulo = "TAMANHO DOS DIRETÓRIOS DE CACHE" if resposta == "3" else "TAMANHO DAS PASTAS DA RAIZ"
                print(f"\n{titulo}")
                if resultados:
                    print(tabulate(
                        [(tipo, descricao, valor, unidade, horario_local(horario))
                         for tipo, descricao, valor, unidade, horario in resultados],
                        headers=["Tipo", "Descrição", "Valor", "Unidade", "Horário"],
                        tablefmt="grid"
                    ))
                else:
                    indisponivel = resposta == "3" and os.name != "posix"
                    mensagem = "Métrica disponível somente em Linux/Ubuntu." if indisponivel else "Ainda não há capturas disponíveis. Aguarde a próxima coleta."
                    print(mensagem)
            finally:
                if cursor is not None:
                    cursor.close()
                if conexao is not None:
                    conexao.close()
            voltar()
        elif resposta == "0":
            limpar_menu()
            break
        else:
            print("Opção inválida, tente novamente")
            time.sleep(2)

def main():
    if sys.argv[1:] not in ([], ["--coletar"]):
        print("Use --coletar para executar sem o menu.")
        return
    variavel("DB_USER")
    variavel("DB_PASSWORD")
    cnpj_da_empresa()
    mac_da_maquina()
    parar = threading.Event()
    def encerrar(*_):
        parar.set()
        if sys.argv[1:] != ["--coletar"]:
            raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, encerrar)
    signal.signal(signal.SIGINT, encerrar)
    if sys.argv[1:] == ["--coletar"]:
        captura_continua(parar)
        return

    limpar_menu()
    print("""
+--------------------------------------------+-----------------------------------------+
|                    INICIANDO O SISTEMA DE MONITORAMENTO                              |
+--------------------------------------------+-----------------------------------------+
""")
    time.sleep(2)
    limpar_menu()

    print("""
+--------------------------------------------+-----------------------------------------+
|                    CONECTANDO AO BANCO DE DADOS...                                   |
+--------------------------------------------+-----------------------------------------+
""")

    pronto = threading.Event()
    thread_secundaria = threading.Thread(target=captura_continua, args=(parar, pronto))
    thread_secundaria.start()
    try:
        if not pronto.wait(20):
            raise ValueError("Não foi possível concluir a primeira coleta em 20 segundos.")
        coleta = consultar_coleta()
        maquina_id = coleta["maquina_id"]
        print("""
+--------------------------------------------+-----------------------------------------+
|                    CONEXÃO COM O BANCO DE DADOS REALIZADA                            |
+--------------------------------------------+-----------------------------------------+
""")
        if coleta["maquina_encontrada"]:
            msg_busca = f"Máquina encontrada com o ID {maquina_id}"
            print("""
+--------------------------------------------+-----------------------------------------+
| {:<84} |
+--------------------------------------------+-----------------------------------------+
""".format(msg_busca))
            print("""
+--------------------------------------------+-----------------------------------------+
|                     SERVIDOR ATUALIZADO COM SUCESSO                                  |
+--------------------------------------------+-----------------------------------------+
""")
        else:
            msg_cadastro = f"Máquina {maquina_id} cadastrada!"
            print("""
+--------------------------------------------+-----------------------------------------+
| {:<85} |
+--------------------------------------------+-----------------------------------------+
""".format(msg_cadastro))

        if coleta["configuracoes_criadas"] == 3:
            print("""
+--------------------------------------------+-----------------------------------------+
|           NENHUMA CONFIGURAÇÃO ENCONTRADA - APLICANDO PADRÃO                         |
+--------------------------------------------+-----------------------------------------+
""")
        if coleta["configuracoes_criadas"]:
            print("Configuração padrão criada")

        print("\n")
        print("""
+--------------------------------------------+-----------------------------------------+
|                           COMPONENTES MONITORADOS                                    |
+--------------------------------------------+-----------------------------------------+""")
        for configuracao_id, comp_id, comp_nome in coleta["componentes"]:
            item = f"ID {comp_id} - Componente {comp_nome}"
            print(f"| {item:<84} |")
        print("+--------------------------------------------+-----------------------------------------+")

        info_servidor = f"ID do servidor: {maquina_id}"
        print("""
+--------------------------------------------+-----------------------------------------+
| {:<84} |
+--------------------------------------------+-----------------------------------------+
""".format(info_servidor))
        time.sleep(2)
        limpar_menu()

        while not parar.is_set():
            try:
                coleta = consultar_coleta()
                componentes_ativos = [(comp_id, comp_nome) for _, comp_id, comp_nome in coleta["componentes"]]
            except ValueError as erro:
                print(f"Não foi possível atualizar os componentes: {erro}")
                componentes_ativos = []
            menu_principal(componentes_ativos)
            menus = {}
            funcoes_menu = {"CPU": menu_cpu, "Memória": menu_memoria, "Disco": menu_disco}
            for opcao, (comp_id, comp_nome) in enumerate(componentes_ativos, 4):
                menus[str(opcao)] = funcoes_menu[comp_nome]
            resposta = input("Digite a opção desejada: ").strip().lower()
            try:
                if resposta == "0":
                    limpar_menu()
                    print("Encerrando o sistema de monitoramento...")
                    break
                elif resposta == "1":
                    informacoes_servidor()
                elif resposta == "2":
                    consulta_completa(componentes_ativos)
                elif resposta == "3":
                    consulta_banco()
                elif resposta in menus:
                    menus[resposta]()
                else:
                    print("Opção inválida, tente novamente.")
                    time.sleep(2.5)
                    limpar_menu()
            except (mysql.Error, p.Error, OSError, ValueError) as erro:
                print(f"Não foi possível concluir a consulta: {erro}")
    except (KeyboardInterrupt, EOFError):
        pass
    except ValueError as erro:
        print(f"Não foi possível iniciar o menu: {erro}")
    finally:
        parar.set()
        thread_secundaria.join()
        print("Programa encerrado.")


if __name__ == "__main__":
    main()
