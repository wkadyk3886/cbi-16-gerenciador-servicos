# -*- coding: utf-8 -*-
"""
cbi_bridge_http_adapter.py — Tradução de payloads canônicos (AP08 / Calibrações)
para chamadas HTTP locais nos editores AP01..AP07 e detecção de conflitos /
remapeamento seguro de índices físicos Paradox (AP02 / AP03).

100% Python 3.11 stdlib.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Tuple


_VOLATILE_KEYS = ("id", "row_id", "record_id", "_index")


def canonical_record_hash(
    record: Dict[str, Any],
    ignore_keys: Tuple[str, ...] = _VOLATILE_KEYS,
) -> str:
    """Calcula SHA-256 canônico de um registro ignorando índices físicos/voláteis."""
    if not isinstance(record, dict):
        return hashlib.sha256(b"").hexdigest()
    ignore = {str(k).lower() for k in ignore_keys}
    filtered = {
        k: v
        for k, v in record.items()
        if str(k).lower() not in ignore
    }
    raw = json.dumps(filtered, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _norm_plate(val: Any) -> str:
    return re.sub(r"[^A-Z0-9]", "", str(val or "").strip().upper())


def _norm_date(val: Any) -> str:
    s = str(val or "").strip()
    if not s:
        return ""
    s_date = s.split(" ")[0]
    m_br = re.match(r"^(\d{2})/(\d{2})/(\d{4})$", s_date)
    if m_br:
        return f"{m_br.group(3)}-{m_br.group(2)}-{m_br.group(1)}"
    m_iso = re.match(r"^(\d{4})-(\d{2})-(\d{2})$", s_date)
    if m_iso:
        return s_date
    return s_date


def extract_business_key(app_id: str, record: Dict[str, Any]) -> Dict[str, str]:
    """Extrai chave de negócio normalizada (placa/data/hora) para auxílio em remapeamento."""
    if not isinstance(record, dict):
        return {}
    placa = _norm_plate(
        record.get("PLACA")
        or record.get("CLI_PLACA")
        or record.get("Placa")
        or record.get("placa")
    )
    data = _norm_date(
        record.get("DATA")
        or record.get("DATA_HORA")
        or record.get("DATA_TESTE")
        or record.get("CLI_DATA")
        or record.get("Data")
        or record.get("data")
    )
    hora = str(
        record.get("HORA_INI")
        or record.get("HORA_TESTE")
        or record.get("Hora")
        or record.get("hora")
        or ""
    ).strip()
    out: Dict[str, str] = {}
    if placa:
        out["placa"] = placa
    if data:
        out["data"] = data
    if hora:
        out["hora"] = hora
    return out


def _unwrap_record(app_id: str, resp: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(resp, dict):
        return None
    if app_id == "AP02" and isinstance(resp.get("record"), dict):
        return resp["record"]
    if app_id == "AP03" and isinstance(resp.get("item"), dict):
        return resp["item"]
    if app_id in ("AP04", "AP05") and isinstance(resp.get("report"), dict):
        return resp["report"]
    if app_id == "AP06" and isinstance(resp.get("data"), dict):
        return resp["data"]
    return resp


def _extract_row_index(app_id: str, rec: Dict[str, Any]) -> Optional[str]:
    if app_id == "AP02":
        val = rec.get("record_id") if rec.get("record_id") is not None else rec.get("id")
        if val is None:
            val = rec.get("_index")
        return str(val) if val is not None else None
    if app_id == "AP03":
        val = rec.get("row_id") if rec.get("row_id") is not None else rec.get("id")
        if val is None:
            val = rec.get("_index")
        return str(val) if val is not None else None
    return None


def _build_fetch_path(app_id: str, subpath: str, target_id_hint: Optional[str] = None) -> Optional[str]:
    clean = subpath.split("?", 1)[0].rstrip("/")
    if app_id == "AP01":
        tid = target_id_hint
        if not tid and clean.startswith("/api/laudo/excluir/"):
            tid = clean.split("/")[-1]
        return f"/api/laudo/{tid}" if tid else None
    if app_id == "AP02":
        m = re.match(r"^/api/records/(\d+)", clean)
        return f"/api/records/{m.group(1)}" if m else None
    if app_id == "AP03":
        m = re.match(r"^/api/laudos/(\d+)", clean)
        return f"/api/laudos/{m.group(1)}" if m else None
    if app_id in ("AP04", "AP05"):
        m = re.match(r"^/api/reports/(\d+)", clean)
        return f"/api/reports/{m.group(1)}" if m else None
    if app_id == "AP06":
        m = re.match(r"^/api/laudos/(.+?)(?:/duplicate)?$", clean)
        return f"/api/laudos/{m.group(1)}" if m else None
    if app_id == "AP07":
        m = re.match(r"^/api/(?:laudos|laudo|veiculos)/([^/]+)", clean)
        if m:
            return f"/api/laudo/{m.group(1)}"
        if target_id_hint:
            return f"/api/laudo/{target_id_hint}"
    return None


def resolve_conflict_and_target(
    app_id: str,
    method: str,
    subpath: str,
    base_record_hash: Optional[str],
    business_key: Optional[Dict[str, str]],
    fetch_one_fn: Callable[[str], Optional[Dict[str, Any]]],
    fetch_list_fn: Callable[[], List[Dict[str, Any]]],
    target_id_hint: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Valida conflito otimista para edições/exclusões e remapeia com segurança
    índices físicos Paradox (AP02 / AP03) se deslocados por ensaios novos.
    """
    if not base_record_hash:
        return {"ok": True, "resolved_subpath": subpath, "remapped": False}

    aid = str(app_id).upper()
    fetch_path = _build_fetch_path(aid, subpath, target_id_hint=target_id_hint)
    current_raw = fetch_one_fn(fetch_path) if fetch_path else None
    current_rec = _unwrap_record(aid, current_raw)

    if current_rec is not None:
        cur_hash = canonical_record_hash(current_rec)
        if cur_hash == base_record_hash:
            return {"ok": True, "resolved_subpath": subpath, "remapped": False}

    # Para chaves estáveis (AP01, AP04, AP05, AP06, AP07), qualquer divergência é conflito imediato
    if aid not in ("AP02", "AP03"):
        return {
            "ok": False,
            "conflict": True,
            "reason": "RECORD_MODIFIED_ON_STATION",
            "current_record": current_rec,
        }

    # Para Paradox por índice físico (AP02/AP03): busca exatamente 1 correspondência exata
    bkey = dict(business_key or {})
    matches: List[Tuple[str, Dict[str, Any]]] = []
    for item in fetch_list_fn() or []:
        rec = _unwrap_record(aid, item)
        if rec is None:
            continue
        if canonical_record_hash(rec) != base_record_hash:
            continue
        if bkey:
            item_bk = extract_business_key(aid, rec)
            if bkey.get("placa") and item_bk.get("placa") and bkey["placa"] != item_bk["placa"]:
                continue
            if bkey.get("data") and item_bk.get("data") and bkey["data"] != item_bk["data"]:
                continue
        new_idx = _extract_row_index(aid, rec)
        if new_idx is not None:
            matches.append((new_idx, rec))

    if len(matches) == 1:
        new_idx, _ = matches[0]
        clean_path, _, q = subpath.partition("?")
        if aid == "AP02":
            new_clean = re.sub(r"^/api/records/\d+", f"/api/records/{new_idx}", clean_path)
            old_m = re.match(r"^/api/records/(\d+)", clean_path)
        else:
            new_clean = re.sub(r"^/api/laudos/\d+", f"/api/laudos/{new_idx}", clean_path)
            old_m = re.match(r"^/api/laudos/(\d+)", clean_path)
        resolved = f"{new_clean}?{q}" if q else new_clean
        return {
            "ok": True,
            "resolved_subpath": resolved,
            "remapped": True,
            "old_index": old_m.group(1) if old_m else None,
            "new_index": new_idx,
        }

    return {
        "ok": False,
        "conflict": True,
        "matches": len(matches),
        "reason": "PARADOX_INDEX_AMBIGUOUS" if len(matches) > 1 else "RECORD_MODIFIED_OR_DELETED",
        "current_record": current_rec,
    }


def _split_marca_modelo(marca_modelo: str) -> Tuple[str, str]:
    raw = str(marca_modelo or "MERCEDES-BENZ/ATEGO 2426").strip()
    if "/" in raw:
        m, mod = raw.split("/", 1)
        return m.strip(), mod.strip()
    return raw, raw


def _split_ano(ano_modelo_raw: Any) -> Tuple[str, str]:
    s = str(ano_modelo_raw or "2020/2020").strip()
    parts = s.split("/")
    fab = parts[0].strip() if parts and parts[0].strip() else "2020"
    mod = parts[1].strip() if len(parts) > 1 and parts[1].strip() else fab
    return fab, mod


def _br_date_from_iso(data_emissao_iso: Any) -> Tuple[str, str]:
    s = str(data_emissao_iso or "").strip()[:10]
    try:
        dt = datetime.strptime(s, "%Y-%m-%d")
        return dt.strftime("%Y-%m-%d"), dt.strftime("%d/%m/%Y")
    except Exception:
        dt = datetime.now()
        return dt.strftime("%Y-%m-%d"), dt.strftime("%d/%m/%Y")


def _num_comma(val: Any, default: str = "0,20") -> str:
    if val in (None, "", "NA"):
        return default
    return str(val).replace(".", ",")


def translate_bridge_laudo_to_http(app_id: str, laudo_data: Dict[str, Any]) -> List[Dict[str, Any]]:
    """
    Traduz um laudo unificado do Gerador de Laudos (AP08) em requisição(ões) HTTP
    compatíveis com a API local do editor APxx na estação.
    """
    aid = str(app_id).upper()
    placa = str(laudo_data.get("placa") or "").strip().upper()
    num_cert = str(laudo_data.get("numero_certificado") or "").strip()
    marca, modelo = _split_marca_modelo(str(laudo_data.get("marca_modelo") or ""))
    ano_fab, ano_mod = _split_ano(laudo_data.get("ano_modelo"))
    cliente_nome = str(laudo_data.get("cliente_nome") or "CLIENTE PADRAO").strip()
    cliente_doc = str(
        laudo_data.get("cliente_cnpj")
        if laudo_data.get("cliente_cnpj") not in (None, "", "NA")
        else (laudo_data.get("cliente_cpf") or "")
    ).strip()
    iso_date, br_date = _br_date_from_iso(laudo_data.get("data_emissao"))
    rt_nome = str(laudo_data.get("rt_nome") or "RESPONSAVEL TECNICO").strip()
    now_hms = datetime.now().strftime("%H:%M:%S")

    if aid == "AP01":
        rui = laudo_data.get("dados_ruido") or laudo_data.get("dados_ruido_json") or {}
        if isinstance(rui, str):
            try:
                rui = json.loads(rui)
            except Exception:
                rui = {}
        lim_db = float(rui.get("ruido_max_limite", 92.0) or 92.0)
        rpm_ensaio = int(rui.get("rotacao_ensaio_rpm", 1500) or 1500)
        rpm_ml = int(rui.get("marcha_lenta_rpm", 750) or 750)
        target_max = float(rui.get("ruido_maximo", lim_db - 2.0) or (lim_db - 2.0))
        fundo_base = float(rui.get("ruido_fundo", 65.0) or 65.0)
        points = rui.get("points") or [
            {"hora": now_hms, "rpm": str(rpm_ensaio), "db": f"{target_max:.1f}", "desacelera": "0"}
            for _ in range(3)
        ]
        body = {
            "is_new": True,
            "CLI_PLACA": placa,
            "CLI_NOME": cliente_nome,
            "CLI_DOCUMENTO": cliente_doc,
            "CLI_MODELO": f"{marca}/{modelo}",
            "CLI_MONTADORA": marca,
            "CLI_ANO": str(ano_fab),
            "CLI_ANO_MOD": str(ano_mod),
            "CLI_DATA": f"{br_date}  {now_hms}",
            "CLI_NOME_INSPETOR": rt_nome,
            "CLI_LIMITE": f"{lim_db:.1f}",
            "CLI_LIMITE_DB": f"{lim_db:.1f};",
            "CLI_LIMITE_RPM": f"{rpm_ensaio};",
            "CLI_ML_RPM": f"{rpm_ml};",
            "CLI_FUNDO_INI": f"{fundo_base:.1f}",
            "CLI_FUNDO_FIM": f"{fundo_base:.1f}",
            "CLI_FUNDO_BASE": f"{fundo_base:.1f}",
            "points": points,
        }
        return [{"method": "POST", "subpath": "/api/laudo/salvar", "body": body}]

    if aid == "AP02":
        gases = laudo_data.get("dados_gases") or laudo_data.get("dados_gases_json") or {}
        if isinstance(gases, str):
            try:
                gases = json.loads(gases)
            except Exception:
                gases = {}
        gnv = gases.get("gnv") or {}
        flex = gases.get("flex") or {}
        use_gnv = str(gnv.get("resultado", "NÃO APLICÁVEL")).upper() not in ("NÃO APLICÁVEL", "NA", "")
        src_g = gnv if use_gnv else flex
        rec = {
            "PLACA": placa,
            "DATA": br_date,
            "HORA_INI": now_hms,
            "HORA_FINAL": now_hms,
            "MARCA": marca,
            "MODELO": modelo,
            "MARCA_MODELO": f"{marca}/{modelo}",
            "ANO_FAB": str(ano_fab),
            "ANO_MOD": str(ano_mod),
            "COMBUSTIVEL": "GNV" if use_gnv else "ALCOOL/GASOLINA",
            "NOME": rt_nome,
            "cliente_nome": cliente_nome,
            "cliente_cpf_cnpj": cliente_doc,
            "TEMP_MOTOR": _num_comma(src_g.get("temp_motor", 82.0), "82,0"),
            "RES_VISUAL": "A",
            "RES_MED": "A" if str(gases.get("resultado_final", "APROVADO")).upper().startswith("APROV") else "R",
            "TOT_ESCAP": "1",
            "TOT_COMBUS": "2" if use_gnv else "1",
            "RPM_ML_ESC_1_COMB_1": str(src_g.get("rpm_lenta") if src_g.get("rpm_lenta") not in (None, "NA") else 850),
            "CO_ML_ESC_1_COMB_1": _num_comma(src_g.get("med_co_lenta"), "0,18"),
            "HC_ML_ESC_1_COMB_1": str(src_g.get("med_hc_lenta") if src_g.get("med_hc_lenta") not in (None, "NA") else 22),
            "CO2_ML_ESC_1_COMB_1": _num_comma(src_g.get("med_co2_lenta"), "13,20"),
            "COC_ML_ESC_1_COMB_1": _num_comma(src_g.get("cor_coc_lenta"), "0,19"),
            "HCC_ML_ESC_1_COMB_1": str(src_g.get("cor_hcc_lenta") if src_g.get("cor_hcc_lenta") not in (None, "NA") else 24),
            "DIL_ML_ESC_1_COMB_1": _num_comma(src_g.get("cor_dil_lenta"), "1,02"),
            "RPM_2500_ESC_1_COMB_1": str(src_g.get("rpm_2500") if src_g.get("rpm_2500") not in (None, "NA") else 2520),
            "CO_2500_ESC_1_COMB_1": _num_comma(src_g.get("med_co_2500"), "0,15"),
            "HC_2500_ESC_1_COMB_1": str(src_g.get("med_hc_2500") if src_g.get("med_hc_2500") not in (None, "NA") else 18),
            "CO2_2500_ESC_1_COMB_1": _num_comma(src_g.get("med_co2_2500"), "13,50"),
            "COC_2500_ESC_1_COMB_1": _num_comma(src_g.get("cor_coc_2500"), "0,16"),
            "HCC_2500_ESC_1_COMB_1": str(src_g.get("cor_hcc_2500") if src_g.get("cor_hcc_2500") not in (None, "NA") else 19),
            "DIL_2500_ESC_1_COMB_1": _num_comma(src_g.get("cor_dil_2500"), "1,04"),
        }
        return [{"method": "POST", "subpath": "/api/records", "body": {"db_type": "otto", "record": rec}}]

    opa = laudo_data.get("dados_opacidade") or laudo_data.get("dados_opacidade_json") or {}
    if isinstance(opa, str):
        try:
            opa = json.loads(opa)
        except Exception:
            opa = {}
    leituras_k = opa.get("opacidade_leituras") or [0.28, 0.25, 0.27, 0.24]
    leituras_rpm = opa.get("aceleracao_leituras") or [2350, 2380, 2360, 2370]
    lim_k = float(opa.get("opacidade_maxima_permitida", 1.43) or 1.43)
    med_k = float(opa.get("resultado_valor", 0.26) or 0.26)
    status_opa = str(opa.get("resultado_status", "APROVADO")).upper()
    temp_motor = float(opa.get("temperatura_motor", 85.0) or 85.0)
    rpm_lenta = int(opa.get("rotacao_lenta_medida", 700) or 700)
    rpm_max = int(opa.get("rotacao_maxima_medida", 2380) or 2380)

    if aid == "AP03":
        body = {
            "PLACA": placa,
            "NUM_OS": num_cert,
            "DATA_HORA": br_date,
            "MARCA": marca,
            "MODELO": modelo,
            "ANO_FABRICACAO": ano_fab,
            "ANO_MODELO": ano_mod,
            "NOME_CONDUTOR": cliente_nome,
            "NOME_INSPETOR": rt_nome,
            "CONCENTRACAO_K": f"{lim_k:.2f}".replace(".", ","),
            "MEDIA_K": f"{med_k:.2f}".replace(".", ","),
            "RES_OPA": status_opa,
            "TEMP_OLEO": str(int(round(temp_motor))),
            "RPM_MIN_MARCHA": str(opa.get("limite_lenta_min", 500)),
            "RPM_MAX_MARCHA": str(opa.get("limite_lenta_max", 900)),
            "RPM_MARCHA": str(rpm_lenta),
            "RPM_MIN_CORTE": str(opa.get("limite_aceleracao_min", 2150)),
            "RPM_MAX_CORTE": str(opa.get("limite_aceleracao_max", 2550)),
            "RPM_CORTE": str(rpm_max),
        }
        for idx_k, kv in enumerate(leituras_k[:4]):
            body[f"K{idx_k + 4:02d}"] = f"{float(kv):.2f}".replace(".", ",")
        for idx_r, rv in enumerate(leituras_rpm[:4]):
            body[f"RPM{idx_r + 4:02d}"] = str(int(rv))
        return [{"method": "POST", "subpath": "/api/laudos", "body": body}]

    if aid in ("AP04", "AP05"):
        k_vals = [float(x) for x in leituras_k[:4]]
        while len(k_vals) < 4:
            k_vals.append(med_k)
        r_vals = [int(x) for x in leituras_rpm[:4]]
        while len(r_vals) < 4:
            r_vals.append(rpm_max)
        body = {
            "NUMERO_TESTE": int(num_cert) if num_cert.isdigit() else None,
            "DATA_TESTE": iso_date,
            "HORA_TESTE": now_hms,
            "PLACA": placa,
            "VEICULO": modelo,
            "FABRICANTE": marca,
            "ANO_FABRICACAO": int(ano_fab) if ano_fab.isdigit() else 2020,
            "ANO_MODELO": int(ano_mod) if ano_mod.isdigit() else 2020,
            "CLIENTE": cliente_nome,
            "OPERADOR_TESTE": rt_nome,
            "RPM_LENTA_MIN": int(opa.get("limite_lenta_min", 500) or 500),
            "RPM_LENTA_MAX": int(opa.get("limite_lenta_max", 900) or 900),
            "RPM_ALTA_MIN": int(opa.get("limite_aceleracao_min", 2150) or 2150),
            "RPM_ALTA_MAX": int(opa.get("limite_aceleracao_max", 2550) or 2550),
            "OPACIDADE_MAX": lim_k,
            "MEDIA_K": med_k,
            "RESULTADOTESTE": "A" if status_opa.startswith("APROV") else "R",
            "RESULTADOFINAL": "A" if status_opa.startswith("APROV") else "R",
            "RPMLENTAAFERIDA": rpm_lenta,
            "RPMLENTA_DET": rpm_lenta,
            "RPMCORTEAFERIDA": rpm_max,
            "RPMCORTE_DET": rpm_max,
            "EXPURGO": 1,
            "NR_MEDICOES_VALIDAS": 3,
            "NR_MEDICOES_TOTAIS": 4,
            "K1": k_vals[0], "K2": k_vals[1], "K3": k_vals[2], "K4": k_vals[3],
            "RPM_LENTA1": rpm_lenta, "RPM_LENTA2": rpm_lenta, "RPM_LENTA3": rpm_lenta, "RPM_LENTA4": rpm_lenta,
            "RPM_CORTE1": r_vals[0], "RPM_CORTE2": r_vals[1], "RPM_CORTE3": r_vals[2], "RPM_CORTE4": r_vals[3],
            "TEMPERATURA1": temp_motor, "TEMPERATURA2": temp_motor, "TEMPERATURA3": temp_motor, "TEMPERATURA4": temp_motor,
            "TEMPO_ACEL1": 1.6, "TEMPO_ACEL2": 1.5, "TEMPO_ACEL3": 1.5, "TEMPO_ACEL4": 1.5,
        }
        return [{"method": "POST", "subpath": "/api/reports", "body": body}]

    if aid in ("AP06", "AP07"):
        fre = laudo_data.get("dados_freio") or laudo_data.get("dados_freio_json") or {}
        if isinstance(fre, str):
            try:
                fre = json.loads(fre)
            except Exception:
                fre = {}
        body = {
            "placa": placa,
            "marca": marca,
            "modelo": modelo,
            "cliente": cliente_nome,
            "operador": rt_nome,
            "os": num_cert or "1001",
            "data": br_date,
            "hora": now_hms,
            **{k: v for k, v in fre.items() if k not in ("placa", "marca", "modelo")},
        }
        return [{"method": "POST", "subpath": "/api/laudos", "body": body}]

    raise ValueError(f"App não suportado para BRIDGE_SYNC_LAUDO: {app_id}")


def translate_calibration_sync(
    app_id: str,
    snapshot_data: Dict[str, Any],
    target_app_dir: str,
) -> Dict[str, Any]:
    """Grava atomicamente cbi_calibracoes_ativas.json no diretório local do editor na estação."""
    if not target_app_dir:
        return {"ok": False, "error": f"Diretório do aplicativo {app_id} não informado."}
    os.makedirs(target_app_dir, exist_ok=True)
    dst = os.path.join(os.path.abspath(target_app_dir), "cbi_calibracoes_ativas.json")
    tmp = f"{dst}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(snapshot_data, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, dst)
    return {"ok": True, "app_id": app_id, "file": dst}
