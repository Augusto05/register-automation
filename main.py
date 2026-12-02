import sys
import time
import random
import logging
from datetime import datetime
from config import (
    BASE_DIR,
    INTERVAL_BETWEEN_LEADS,
    INTERVAL_JITTER,
    IDLE_KEEP_ALIVE_INTERVAL,
    REPESCAGEM_HOUR,
    REPESCAGEM_MINUTE,
    get_robot_id
)
from db import (
    init_db,
    is_row_processed,
    record_processed_row,
    get_processed_row_status,
    get_last_repescagem_date,
    set_last_repescagem_date,
    is_repescagem_attempted,
    record_repescagem_attempt,
    record_lead,
    update_heartbeat,
    get_stats_today,
    is_bot_paused,
    consume_force_check
)
from sheets import (
    fetch_pending_leads,
    fetch_repescagem_leads,
    update_sheet_status,
    reserve_sheet_lead,
    prioritize_leads_for_robot
)
from rpa import SalesforceRPA
from license import LicenseController, TokenLogSanitizer

_sanitizer = TokenLogSanitizer()
_stream_handler = logging.StreamHandler()
_stream_handler.addFilter(_sanitizer)
_file_handler = logging.FileHandler(str(BASE_DIR / "bot_execution.log"), encoding="utf-8")
_file_handler.addFilter(_sanitizer)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[_stream_handler, _file_handler]
)

def prevent_windows_sleep():
    """Impede que o Windows suspenda ou durma por inatividade enquanto o robô roda."""
    if sys.platform == "win32":
        try:
            import ctypes
            ES_CONTINUOUS = 0x80000000
            ES_SYSTEM_REQUIRED = 0x00000001
            ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
            logging.info("[Sistema] Modo anti-suspensão do Windows ativado.")
        except Exception as e:
            logging.warning(f"[Sistema] Aviso ao configurar anti-suspensão: {e}")

def wait_with_heartbeat(seconds: int, action_prefix: str, license_ctrl: LicenseController = None) -> bool:
    """
    Aguarda o intervalo atualizando o batimento a cada 2 segundos.
    Respeita pausas, sinal de verificação imediata e checagem periódica de licença.
    Retorna True se pode prosseguir, ou False se o robô foi bloqueado por licença.
    """
    start = time.time()
    while time.time() - start < seconds:
        if license_ctrl is not None:
            liberado, _ = license_ctrl.verificar_se_necessario()
            if not liberado:
                return False

        # Se o usuário clicou em forçar verificação
        if consume_force_check():
            logging.info("[Controle] Verificação imediata solicitada pelo usuário.")
            return True

        # Se o usuário pausou o robô
        while is_bot_paused():
            update_heartbeat("PAUSADO", "Robô pausado pelo usuário. Clique em Retomar para continuar.")
            time.sleep(1)

        remaining = int(seconds - (time.time() - start))
        update_heartbeat("AGUARDANDO_INTERVALO", f"{action_prefix} (próximo em {remaining}s)")
        time.sleep(min(2, max(1, remaining)))
    return True

def run_automation_loop():
    logging.info("Iniciando Automação de Leads Salesforce C6 Bank (24/7)...")
    prevent_windows_sleep()
    init_db()

    # 1. Conferência obrigatória da assinatura ao abrir
    update_heartbeat("INICIANDO", "Conferindo assinatura do escritório...")
    license_ctrl = LicenseController(persist_db=True)
    liberado, motivo = license_ctrl.verificar_se_necessario()
    if not liberado:
        logging.error(f"Execução interrompida na validação inicial: {motivo}")
        return

    update_heartbeat("INICIANDO", "Carregando navegador Chrome com perfil persistente...")

    rpa = SalesforceRPA(headless=False)
    rpa.start()

    logging.info("Navegador iniciado. Acessando Salesforce Leads...")
    try:
        rpa.navigate_to_leads()
    except Exception as e:
        logging.warning(f"Aviso inicial ao abrir Leads: {e}")
    
    # Verificação explícita de login
    from db import is_manual_login_confirmed
    if not rpa.is_logged_in() and not is_manual_login_confirmed():
        logging.warning("ATENÇÃO: Faça o login na janela aberta do Chrome (usuário, senha e 2FA).")
        while not rpa.is_logged_in() and not is_manual_login_confirmed():
            liberado, _ = license_ctrl.verificar_se_necessario()
            if not liberado:
                rpa.stop()
                return
            update_heartbeat("AGUARDANDO_LOGIN", "Aguardando login no Chrome... (faça login na janela aberta)")
            time.sleep(2)
        logging.info("Login detectado com sucesso!")
        # Uma vez logado, navega para a tela de leads
        try:
            rpa.navigate_to_leads()
        except Exception:
            pass

    update_heartbeat("OCIOSO", "Login autenticado! Iniciando monitoramento da planilha...")
    last_keep_alive = time.time()

    while True:
        try:
            # Verifica assinatura (1x por dia ou 1x por hora em contingência)
            liberado, _ = license_ctrl.verificar_se_necessario()
            if not liberado:
                rpa.stop()
                break

            # Verifica se o robô foi colocado em pausa pelo usuário
            while is_bot_paused():
                liberado, _ = license_ctrl.verificar_se_necessario()
                if not liberado:
                    rpa.stop()
                    return
                update_heartbeat("PAUSADO", "Robô pausado. Clique em 'Retomar' para voltar.")
                time.sleep(2)

            robot_id = get_robot_id()

            # =====================================================================
            # ROTINA DIÁRIA DE REPESCAGEM ÀS 18H (leads do dia com status vazio)
            # =====================================================================
            now_dt = datetime.now()
            today_str = now_dt.strftime("%Y-%m-%d")
            if (now_dt.hour, now_dt.minute) >= (REPESCAGEM_HOUR, REPESCAGEM_MINUTE) and get_last_repescagem_date() != today_str:
                update_heartbeat("REPESCAGEM", f"[{robot_id}] Repescagem 18h: varrendo leads de hoje com status vazio...")
                repescagem_rows = fetch_repescagem_leads(target_date=today_str)

                # Mantém apenas leads do dia com status vazio na planilha,
                # desconsiderando indisponíveis/já indicados e leads já tentados nesta repescagem
                elegiveis_repescagem = []
                for l in repescagem_rows:
                    r_idx = l["row_index"]
                    c = l["cnpj"]
                    if is_repescagem_attempted(today_str, r_idx, c):
                        continue
                    local_st = (get_processed_row_status(r_idx, c) or "").strip().upper()
                    if local_st in ("CADASTRADO", "INDISPONIVEL", "INDISPONÍVEL", "REPESCAGEM - INDICADO"):
                        continue
                    elegiveis_repescagem.append(l)

                sorted_repescagem = prioritize_leads_for_robot(elegiveis_repescagem, robot_id)

                if sorted_repescagem:
                    lead = sorted_repescagem[0]
                    cnpj = lead["cnpj"]
                    razao = lead["razao_social"]
                    row_idx = lead.get("row_index", "?")
                    logging.info(f"[{robot_id}] [Repescagem 18h] Selecionado ({len(sorted_repescagem)} restante(s)): Linha {row_idx} - {cnpj} ({razao[:25]})")

                    reserve_sheet_lead(cnpj, f"{robot_id} - Repescagem", row_index=row_idx)
                    update_heartbeat("REPESCAGEM", f"[{robot_id}] Repescagem 18h: indicando {cnpj} ({razao[:18]})")

                    result = rpa.register_lead(lead)
                    raw_status = result["status"]
                    error = result["error"]

                    if result.get("success") or raw_status == "CADASTRADO":
                        final_status = "Repescagem - Indicado"
                        sheet_status = "Repescagem - Indicado"
                        sheet_error = ""
                    elif raw_status == "INDISPONIVEL":
                        final_status = "INDISPONIVEL"
                        sheet_status = "INDISPONIVEL"
                        sheet_error = error
                    else:
                        final_status = "ERRO"
                        sheet_status = ""
                        sheet_error = f"Falha na repescagem 18h: {error}"

                    record_lead(
                        cnpj=cnpj,
                        razao_social=razao,
                        email=lead["email"],
                        telefone=lead["telefone"],
                        status=final_status,
                        error_message=error
                    )
                    record_processed_row(row_idx, cnpj, final_status, error)
                    record_repescagem_attempt(today_str, row_idx, cnpj, final_status, error)
                    update_sheet_status(cnpj, sheet_status, sheet_error, row_index=row_idx)

                    stats = get_stats_today()
                    logging.info(f"[{robot_id}] [Repescagem 18h] Resultado: {final_status} | Erro: {error or 'Nenhum'}")
                    logging.info(f"[{robot_id}] Hoje -> Cadastrados: {stats['cadastrados']} | Indisponíveis: {stats['indisponiveis']}")

                    last_keep_alive = time.time()

                    delay = INTERVAL_BETWEEN_LEADS + random.randint(-INTERVAL_JITTER, INTERVAL_JITTER)
                    logging.info(f"[{robot_id}] [Repescagem 18h] Aguardando {delay}s (2m20s) antes do próximo lead...")
                    pode_continuar = wait_with_heartbeat(delay, f"Repescagem 18h ({final_status}). Rate-limit", license_ctrl=license_ctrl)
                    if not pode_continuar:
                        rpa.stop()
                        return
                    continue
                else:
                    set_last_repescagem_date(today_str)
                    logging.info(f"[{robot_id}] [Repescagem 18h] Varredura concluída para {today_str}! Retomando monitoramento normal.")

            update_heartbeat("CONSULTANDO_PLANILHA", f"[{robot_id}] Buscando novos leads na planilha online...")
            pending_leads = fetch_pending_leads()
            
            # Filtra apenas linhas já processadas por este robô (permite tentar novamente CNPJs repetidos em novas linhas)
            unprocessed_leads = [
                l for l in pending_leads
                if not is_row_processed(l["row_index"], l["cnpj"])
            ]

            # Prioriza a fila em ordem estrita FIFO (de cima para baixo)
            sorted_leads = prioritize_leads_for_robot(unprocessed_leads, robot_id)

            if sorted_leads:
                lead = sorted_leads[0]
                cnpj = lead["cnpj"]
                razao = lead["razao_social"]
                row_idx = lead.get("row_index", "?")
                logging.info(f"[{robot_id}] Selecionado: Linha {row_idx} - {cnpj} ({razao[:25]})")

                # 1. Reserva imediatamente na planilha como PROCESSANDO para impedir que o outro robô concorra
                reserve_sheet_lead(cnpj, robot_id, row_index=row_idx)
                update_heartbeat("PROCESSANDO", f"[{robot_id}] Cadastrando: {cnpj} ({razao[:18]})")

                # 2. Executa o cadastro no Salesforce via RPA
                result = rpa.register_lead(lead)
                status = result["status"]
                error = result["error"]

                # 3. Grava no banco local (histórico + controle por linha)
                record_lead(
                    cnpj=cnpj,
                    razao_social=razao,
                    email=lead["email"],
                    telefone=lead["telefone"],
                    status=status,
                    error_message=error
                )
                record_processed_row(row_idx, cnpj, status, error)

                # 4. Atualiza o status final na linha exata da planilha online
                # Em caso de falha técnica inesperada ('ERRO'), limpa o status de volta para vazio
                # para que a repescagem das 18h tente indicar novamente automaticamente.
                if status == "ERRO":
                    update_sheet_status(cnpj, "", f"Falha inesperada (aguardando repescagem 18h): {error}", row_index=row_idx)
                else:
                    update_sheet_status(cnpj, status, error, row_index=row_idx)

                stats = get_stats_today()
                logging.info(f"[{robot_id}] Resultado: {status} | Erro: {error or 'Nenhum'}")
                logging.info(f"[{robot_id}] Hoje -> Cadastrados: {stats['cadastrados']} | Indisponíveis: {stats['indisponiveis']}")

                last_keep_alive = time.time()

                # 5. Aguarda o intervalo de 2 minutos e 20 segundos
                delay = INTERVAL_BETWEEN_LEADS + random.randint(-INTERVAL_JITTER, INTERVAL_JITTER)
                logging.info(f"[{robot_id}] Aguardando {delay}s (2m20s) antes do próximo lead para evitar bloqueios...")
                pode_continuar = wait_with_heartbeat(delay, f"Lead anterior: {status}. Rate-limit", license_ctrl=license_ctrl)
                if not pode_continuar:
                    rpa.stop()
                    return

            else:
                # Fila vazia: momento de ociosidade
                update_heartbeat("OCIOSO", f"[{robot_id}] Fila zerada. Aguardando novos leads na planilha online...")
                
                # Aguarda até 15s com checagem de força de verificação e pulso de batimento
                for i in range(15):
                    if consume_force_check():
                        logging.info("[Controle] Verificação antecipada solicitada!")
                        break
                    if i % 4 == 0:
                        update_heartbeat("OCIOSO", "Fila zerada. Aguardando novos leads na planilha online...")
                    time.sleep(1)

                # Anti-logoff a cada 4 minutos em momentos de ociosidade
                if time.time() - last_keep_alive >= IDLE_KEEP_ALIVE_INTERVAL:
                    logging.info("[Anti-Logoff] Interação periódica para manter a sessão ativa...")
                    update_heartbeat("OCIOSO", "Anti-logoff: mantendo sessão do C6 ativa...")
                    rpa.keep_alive_interaction()
                    last_keep_alive = time.time()

        except KeyboardInterrupt:
            logging.info("Encerrando automação por solicitação...")
            update_heartbeat("PARADO", "Robô finalizado.")
            rpa.stop()
            break
        except Exception as e:
            logging.error(f"Erro no loop principal: {e}", exc_info=True)
            update_heartbeat("ERRO", f"Recuperando de erro: {str(e)[:35]}")
            time.sleep(10)

if __name__ == "__main__":
    run_automation_loop()
