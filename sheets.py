import io
import re
import requests
import pandas as pd
from datetime import datetime
from typing import List, Dict, Any, Optional
from config import SPREADSHEET_ID, SHEET_GID, APPS_SCRIPT_WEBHOOK_URL

def clean_cnpj(val: Any) -> str:
    """Extrai apenas os números do CNPJ e garante 14 dígitos (preserva zeros à esquerda)."""
    if not val:
        return ""
    digits = re.sub(r"\D", "", str(val))
    if 0 < len(digits) < 14:
        digits = digits.zfill(14)
    return digits

def clean_phone(val: Any) -> str:
    """Higieniza telefone garantindo o formato 55 + 11 dígitos."""
    if not val:
        return ""
    digits = re.sub(r"\D", "", str(val))
    # Se já começar com 55 e tiver 13 dígitos
    if digits.startswith("55") and len(digits) == 13:
        return digits
    # Se tiver 11 dígitos (DDD + 9 dígitos), adiciona 55
    if len(digits) == 11:
        return f"55{digits}"
    # Se tiver 10 dígitos (DDD + 8 dígitos)
    if len(digits) == 10:
        return f"55{digits}"
    # Caso geral: adiciona 55 se ainda não tiver
    if not digits.startswith("55"):
        digits = f"55{digits}"
    return digits

def parse_lead_date(raw_val: Any) -> str:
    """
    Converte a coluna de data/hora da planilha para 'YYYY-MM-DD' no fuso horário local.
    Suporta ISO UTC (ex: '2026-12-02T15:03:18.000Z'), ISO local ('2026-12-02 12:05:54')
    e formato brasileiro ('02/12/2026 12:05:54' ou '02/12/2026').
    """
    if raw_val is None:
        return ""
    s = str(raw_val).strip()
    if not s or s.lower() in ("nan", "none", "null", "undefined"):
        return ""

    # 1. ISO 8601 com timezone (ex: vindo do Apps Script JSON em UTC 'Z')
    try:
        iso_str = s.replace("Z", "+00:00")
        dt = datetime.fromisoformat(iso_str)
        if dt.tzinfo is not None:
            dt = dt.astimezone()
        return dt.strftime("%Y-%m-%d")
    except Exception:
        pass

    # 2. Formatos comuns sem timezone
    for fmt in (
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y-%m-%d",
        "%d/%m/%Y %H:%M:%S",
        "%d/%m/%Y %H:%M",
        "%d/%m/%Y",
    ):
        try:
            return datetime.strptime(s, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue

    # 3. Extração por regex caso venha com milissegundos ou texto extra
    m_iso = re.search(r"(\d{4}-\d{2}-\d{2})", s)
    if m_iso:
        return m_iso.group(1)
    m_br = re.search(r"(\d{2})/(\d{2})/(\d{4})", s)
    if m_br:
        return f"{m_br.group(3)}-{m_br.group(2)}-{m_br.group(1)}"
    return ""

def fetch_pending_leads(spreadsheet_id: str = SPREADSHEET_ID, gid: str = SHEET_GID) -> List[Dict[str, Any]]:
    """
    Lê a planilha online (via Webhook do Apps Script ou CSV direto).
    Retorna apenas os leads pendentes de cadastro.
    """
    df = None

    # 1. Tenta via Webhook do Apps Script se configurado (ideal para planilhas corporativas restritas)
    if APPS_SCRIPT_WEBHOOK_URL:
        try:
            resp = requests.get(APPS_SCRIPT_WEBHOOK_URL, timeout=15)
            if resp.status_code == 200:
                data = resp.json()
                if isinstance(data, list) and len(data) > 0:
                    headers = [str(h) for h in data[0]]
                    rows = data[1:] if len(data) > 1 else []
                    df = pd.DataFrame(rows, columns=headers).astype(str)
        except Exception as e:
            print(f"[Sheets] Erro ao ler via Webhook: {e}")

    # 2. Se não leu via Webhook, tenta ler via CSV público direto
    if df is None:
        if not spreadsheet_id or spreadsheet_id == "SEU_SPREADSHEET_ID_AQUI":
            return []

        match = re.search(r"/d/([a-zA-Z0-9-_]+)", spreadsheet_id)
        clean_id = match.group(1) if match else spreadsheet_id

        csv_url = f"https://docs.google.com/spreadsheets/d/{clean_id}/export?format=csv&gid={gid}"
        try:
            response = requests.get(csv_url, timeout=15)
            response.raise_for_status()
            df = pd.read_csv(io.StringIO(response.content.decode("utf-8", errors="ignore")), dtype=str)
        except Exception as e:
            print(f"[Sheets] Erro ao carregar planilha online via CSV: {e}")
            return []

    try:
        
        # Normaliza cabeçalhos (minúsculo, sem acentos e sem espaços extras)
        col_map = {}
        for c in df.columns:
            c_norm = c.strip().lower()
            if "cnpj" in c_norm:
                col_map["cnpj"] = c
            elif "razao" in c_norm or "social" in c_norm or "empresa" in c_norm or "nome" in c_norm:
                if "cnpj" not in c_norm:
                    col_map["razao_social"] = c
            elif "mail" in c_norm:
                col_map["email"] = c
            elif "fone" in c_norm or "tel" in c_norm or "cel" in c_norm or "whatsapp" in c_norm:
                col_map["telefone"] = c
            elif "status" in c_norm:
                col_map["status"] = c
            elif "data" in c_norm or "hora" in c_norm or "date" in c_norm or "criado" in c_norm:
                col_map["data_hora"] = c

        pending = []
        for idx, row in df.iterrows():
            cnpj_raw = row.get(col_map.get("cnpj", ""), "")
            cnpj = clean_cnpj(cnpj_raw)
            if not cnpj:
                continue

            # Verifica status se houver coluna de status (ignora cadastrados, repescagem, indisponíveis e em andamento)
            status_raw = str(row.get(col_map.get("status", ""), "")).strip()
            if status_raw.lower() in ("nan", "none", "null", "undefined"):
                status_raw = ""
            status_val = status_raw.upper()
            if (
                status_val in ["CADASTRADO", "INDISPONÍVEL", "INDISPONIVEL", "REPESCAGEM - INDICADO"]
                or "PROCESSANDO" in status_val
                or "REPESCAGEM" in status_val
                or "INDICADO" in status_val
            ):
                continue

            razao_social = str(row.get(col_map.get("razao_social", ""), "")).strip()
            email = str(row.get(col_map.get("email", ""), "")).strip()
            if not email or email.lower() in ("nan", "none", "null", "undefined"):
                email = "sememail@email.com.br"
            telefone = clean_phone(row.get(col_map.get("telefone", ""), ""))
            data_hora_raw = str(row.get(col_map.get("data_hora", ""), "")).strip()
            lead_date = parse_lead_date(data_hora_raw)

            pending.append({
                "row_index": idx + 2, # Linha na planilha (1-indexed + cabeçalho)
                "cnpj": cnpj,
                "razao_social": razao_social,
                "email": email,
                "telefone": telefone,
                "status_atual": status_val,
                "data_hora": data_hora_raw,
                "lead_date": lead_date
            })

        return pending

    except Exception as e:
        print(f"[Sheets] Erro ao carregar planilha online: {e}")
        return []

def fetch_repescagem_leads(
    target_date: Optional[str] = None,
    spreadsheet_id: str = SPREADSHEET_ID,
    gid: str = SHEET_GID
) -> List[Dict[str, Any]]:
    """
    Varredura para a Repescagem das 18h:
    Retorna apenas os leads da data informada (padrão: hoje) cujo status na planilha
    ainda esteja estritamente vazio (desconsiderando cadastrados, repescados e indisponíveis).
    """
    date_str = target_date or datetime.now().strftime("%Y-%m-%d")
    pending = fetch_pending_leads(spreadsheet_id=spreadsheet_id, gid=gid)
    return [
        lead for lead in pending
        if lead.get("status_atual", "") == "" and lead.get("lead_date", "") == date_str
    ]

def prioritize_leads_for_robot(leads: List[Dict[str, Any]], robot_id: str) -> List[Dict[str, Any]]:
    """
    Fila Estrita por Ordem de Chegada (FIFO - de cima para baixo):
    Processa os leads rigorosamente na ordem em que entraram na planilha (speed-to-lead máximo).
    Para evitar que Robô 1 e Robô 2 disputem a mesma linha caso consultem no mesmo instante:
    - Robô 1 mira no 1º lead livre do topo (índice 0).
    - Robô 2 mira no 2º lead livre do topo (índice 1, se houver).
    Ambos avançam juntos linha a linha, de cima para baixo, sem deixar nenhum lead esperando.
    """
    if not leads:
        return []

    is_robo_2 = "2" in str(robot_id)
    if is_robo_2 and len(leads) > 1:
        # Robô 2 pega o 2º da fila para andar junto com o Robô 1 sem colisão
        return [leads[1], leads[0]] + leads[2:]

    return list(leads)

def reserve_sheet_lead(cnpj: str, robot_id: str = "Robô", row_index: Optional[int] = None):
    """
    Marca o lead imediatamente como PROCESSANDO na planilha online
    para que o outro robô o ignore instantaneamente.
    """
    hora_str = datetime.now().strftime("%H:%M:%S")
    update_sheet_status(cnpj, "PROCESSANDO", f"Em andamento por {robot_id} ({hora_str})", row_index=row_index)

def update_sheet_status(cnpj: str, status: str, error_message: str = "", row_index: Optional[int] = None):
    """
    Envia a atualização de status para a planilha online se o Apps Script Webhook estiver configurado.
    """
    if not APPS_SCRIPT_WEBHOOK_URL:
        return

    payload = {
        "cnpj": cnpj,
        "status": status,
        "error_message": error_message
    }
    if row_index is not None:
        payload["row_index"] = int(row_index)

    try:
        requests.post(APPS_SCRIPT_WEBHOOK_URL, json=payload, timeout=10)
    except Exception as e:
        print(f"[Sheets] Erro ao sincronizar status na planilha online: {e}")
