import base64
import io
import logging
import os
import re
import time
import xmlrpc.client

from datetime import date

from dotenv import load_dotenv
from fastapi import FastAPI, Form, HTTPException, Query, Request
from starlette.concurrency import run_in_threadpool
import zipfile

from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse

from contract import generate_contract, generate_dodatek, price_summary
import okna

load_dotenv()

ODOO_URL     = os.environ['ODOO_URL']
ODOO_DB      = os.environ['ODOO_DB']
ODOO_USER    = os.environ['ODOO_USER']
ODOO_API_KEY = os.environ['ODOO_API_KEY']
SERVICE_KEY  = os.environ['SERVICE_KEY']

app = FastAPI(title='LUNASTAV Order Service')

# Windows & doors calculator: form section, its script and the price list, inlined into the order form
_HERE = os.path.dirname(os.path.abspath(__file__))
OKNA_HTML = open(os.path.join(_HERE, 'okna_form.html'), encoding='utf-8').read()
OKNA_JS = open(os.path.join(_HERE, 'okna_form.js'), encoding='utf-8').read()
OKNA_CENIK_JSON = __import__('json').dumps(okna.CENIK, ensure_ascii=True, separators=(',', ':'))
OKNA_UOM_IDS = {'Ks': 1, 'm': 9, 'm²': 11, 'km': 10}

# Pochozí plocha / revizní lávka (ceiling add-ons), see _compute_order
POCHOZI_M2_INCL = 750         # Kč per m² incl. VAT
POCHOZI_LAVKA_M2 = 0.625      # 1 m of lávka counts as 0.625 m²
BLOWN_MATERIALS = {'thermofloc', 'supafil'}  # foukaná izolace (not 'strikana')

KOR_SAME_TEXT = 'Shodná s trvalou adresou'


def kor_adresa_value(kor_same, korespondencni_adresa):
    """Korespondenční adresa for the order / PDF: the box ticked (or nothing typed) → same as the permanent address."""
    typed = (korespondencni_adresa or '').strip()
    return typed if (not kor_same and typed) else KOR_SAME_TEXT


def pochozi_free_m2(blown_m2):
    """Free m² of pochozí plocha / lávka: none below 50 m² of blown insulation, 4 m² at 50 m² rising linearly
    to 12 m² at 100 m², then 12 m²."""
    if blown_m2 < 50:
        return 0.0
    return round(min(12.0, 4 + (blown_m2 - 50) * 8 / 50), 2)

_drafts: dict = {}  # token -> draft data for preview/confirm flow

import os as _os, threading as _threading
_LOG_DIR  = _os.environ.get('LOG_DIR', _os.path.dirname(_os.path.abspath(__file__)))
_LOG_FILE = _os.path.join(_LOG_DIR, 'orders_log.jsonl')
_log_lock = _threading.Lock()

def _append_log_entry(entry: dict) -> None:
    import json as _json2
    try:
        line = _json2.dumps(entry, ensure_ascii=False) + '\n'
        with _log_lock:
            with open(_LOG_FILE, 'a', encoding='utf-8') as _lf:
                _lf.write(line)
    except Exception as _le:
        logging.error(f'Log write failed: {_le}')

_SIGN_SIG_TYPE_ID        = 1                          # Signature field type id
_SIGN_COMPANY_PARTNER_ID = 3                          # Lukáš Najman (LUNASTAV signer)
_SIGN_COMPANY_EMAIL      = 'lukas.najman@lunastav.cz'
_SIGN_TEST_PARTNER_ID    = 889                        # Tomáš Najman — TEST ONLY, remove before go-live
_SIGN_TEST_EMAIL         = 'najm.tomas@gmail.com'    # TEST ONLY — remove before go-live

# SMS verification — disabled until SMS provider is configured
# _TWILIO_SID  = os.environ.get('TWILIO_ACCOUNT_SID', '')
# _TWILIO_AUTH = os.environ.get('TWILIO_AUTH_TOKEN', '')
# _TWILIO_FROM = os.environ.get('TWILIO_FROM', '')
# _RAILWAY_URL = 'https://lunastav-orders-production.up.railway.app'
# _sms_codes: dict = {}
# _SMS_TTL          = 600
# _SMS_MAX_ATTEMPTS = 5


def _get_or_create_role(call_fn, name):
    ids = call_fn('sign.item.role', 'search', [[['name', '=', name]]])
    return ids[0] if ids else call_fn('sign.item.role', 'create', [{'name': name}])


_SIGN_ANCHOR = '◆'  # placed invisibly at centre of each signing box in the DOCX


def _anchor_posYs_on_page(page):
    """Odoo posY (0=top, 1=bottom) of the top edge of a sign box centred on each ◆ anchor of a pypdf page."""
    page_height = float(page.mediabox.height)
    anchor_ys = []
    def visitor(text_chunk, cm, tm, fontDict, fontSize):
        if text_chunk and _SIGN_ANCHOR in text_chunk:
            anchor_ys.append(tm[5])  # Y from bottom in PDF points
    page.extract_text(visitor_text=visitor)
    return [round(max(0.05, 1.0 - y / page_height - 0.08), 3) for y in anchor_ys]


def _anchor_posY_on_page(page, label, fallback):
    posYs = _anchor_posYs_on_page(page)
    if posYs:
        logging.warning(f'SIGN_ANCHOR {label}: posY={posYs[0]}')
        return posYs[0]
    logging.warning(f'SIGN_ANCHOR {label}: not found, using fallback={fallback}')
    return fallback


def _sign_locations(reader):
    """(page_1based, posY) of every signing box, found from the ◆ anchors wherever they ended up."""
    locations = []
    for i, page in enumerate(reader.pages):
        for posY in _anchor_posYs_on_page(page):
            locations.append((i + 1, posY))
    logging.warning(f'SIGN_ANCHOR locations: {locations}')
    return locations


def _find_contract_sig_page_and_posY(reader):
    """Return (page_num_1based, posY) for the main contract signature table."""
    for i, page in enumerate(reader.pages):
        text = page.extract_text() or ''
        if ('ílohy' not in text and 'Prilohy' not in text) or 'Najman' not in text:
            continue
        return (i + 1, _anchor_posY_on_page(page, f'contract p={i+1}', 0.47))
    return (None, 0.47)


# ── SMS verification (disabled) ───────────────────────────────────────────────
# Uncomment when SMS provider is configured.
#
# def _normalize_phone(phone: str) -> str:
#     stripped = phone.strip()
#     digits = re.sub(r'[^\d]', '', stripped)
#     if stripped.startswith('+'): return '+' + digits
#     if digits.startswith('00'): return '+' + digits[2:]
#     if digits.startswith('0') and len(digits) == 10: return '+420' + digits[1:]
#     if len(digits) == 9: return '+420' + digits
#     return '+' + digits
#
# def _send_sms(to: str, body: str):
#     from twilio.rest import Client
#     Client(_TWILIO_SID, _TWILIO_AUTH).messages.create(from_=_TWILIO_FROM, to=to, body=body)
#
# def _verify_page(sign_id, partner_id, token, masked_phone, error=''): ...


def _create_sign_request(call_fn, pdf_bytes, order_name, client_partner_id, client_email,
                         company_partner_id=None, company_email=None, salesperson_partner_id=None,
                         client_name='', crm_opportunity='', crm_tipar='', crm_obchodnik='',
                         tipar_partner_id=None, subject=None, extra_vals=None):
    """Upload PDF to Odoo Sign and send signing request. Client signs first, LUNASTAV after.
    order_name is the sign request's reference (P26… for contracts, DCZ26… for dodatky)."""
    company_partner_id = company_partner_id or _SIGN_COMPANY_PARTNER_ID
    company_email      = company_email      or _SIGN_COMPANY_EMAIL

    # Force Czech language so Odoo generates the completion certificate in Czech
    def call(model, method, args, kw=None):
        return call_fn(model, method, args, {'context': {'lang': 'cs_CZ'}, **(kw or {})})
    client_role_id  = _get_or_create_role(call_fn, 'Objednatel')
    company_role_id = _get_or_create_role(call_fn, 'Zhotovitel')

    try:
        from pypdf import PdfReader
        _reader = PdfReader(io.BytesIO(pdf_bytes))
        num_pages = len(_reader.pages)
    except Exception:
        _reader = None
        num_pages = len(re.findall(rb'/Type\s*/Page[^s]', pdf_bytes)) or 5
    last_page = num_pages

    sign_locations = _sign_locations(_reader) if _reader else []
    if not sign_locations:
        # No anchors found: old heuristic (contract signature page + last page)
        if _reader:
            contract_sig_page, contract_sig_posY = _find_contract_sig_page_and_posY(_reader)
            tc_sig_posY = _anchor_posY_on_page(
                _reader.pages[last_page - 1], f'T&C p={last_page}', 0.73)
        else:
            contract_sig_page, contract_sig_posY = None, 0.47
            tc_sig_posY = 0.73
        # If last_page is one past contract_sig_page, it's a blank overflow page — ignore it
        effective_last = (contract_sig_page
                          if contract_sig_page and last_page == contract_sig_page + 1
                          else last_page)
        if contract_sig_page and contract_sig_page != effective_last:
            sign_locations.append((contract_sig_page, contract_sig_posY))
        sign_locations.append((effective_last, tc_sig_posY))

    doc_prefix = f'{client_name} - {order_name}' if client_name else order_name

    # 1. Upload PDF as an attachment
    att_id = call('ir.attachment', 'create', [{
        'name': f'{doc_prefix}.pdf',
        'type': 'binary',
        'datas': base64.b64encode(pdf_bytes).decode(),
        'mimetype': 'application/pdf',
    }])

    # 2. Create the sign template — name drives the signed-document filename
    template_id = call('sign.template', 'create', [{'name': doc_prefix}])

    # 3. Create sign.document linking the attachment to the template
    doc_id = call('sign.document', 'create', [{
        'template_id': template_id,
        'attachment_id': att_id,
        'name': f'{doc_prefix}.pdf',
        'num_pages': num_pages,
    }])

    # 4. Signature fields on every signing box: Objednatel left column, Zhotovitel right column
    for page_num, posY in sign_locations:
        for role_id, posX in [(client_role_id, 0.15), (company_role_id, 0.55)]:
            call('sign.item', 'create', [{
                'template_id': template_id,
                'document_id': doc_id,
                'type_id': _SIGN_SIG_TYPE_ID,
                'responsible_id': role_id,
                'page': page_num,
                'posX': posX, 'posY': posY, 'width': 0.30, 'height': 0.16,
            }])

    # 5. Create the signing request (CRM fields included so they're present when invitation emails fire)
    create_vals = {
        'template_id': template_id,
        'reference': order_name,
        'subject': subject or (f'LUNASTAV - potvrzení SOD {order_name} pro {client_name}' if client_name else f'LUNASTAV - potvrzení SOD {order_name}'),
        'send_channel': 'email',
        'request_item_ids': [
            (0, 0, {'role_id': client_role_id,  'partner_id': client_partner_id}),
            (0, 0, {'role_id': company_role_id, 'partner_id': company_partner_id}),
        ],
    }
    if client_name:      create_vals['x_client_name']       = client_name
    if client_partner_id: create_vals['x_client_partner_id'] = client_partner_id
    if crm_opportunity: create_vals['x_crm_opportunity'] = crm_opportunity
    if crm_tipar:       create_vals['x_crm_tipar']       = crm_tipar
    if crm_obchodnik:   create_vals['x_crm_obchodnik']   = crm_obchodnik
    create_vals.update(extra_vals or {})
    request_id = call('sign.request', 'create', [create_vals])

    # Subscribe salesperson and Tipař as followers so they can see this request
    _followers = [p for p in [salesperson_partner_id, tipar_partner_id] if p]
    if _followers:
        call_fn('sign.request', 'message_subscribe', [[request_id], _followers])

    # Build the direct client signing URL from the access_token on their item
    sign_url = None
    items = call_fn('sign.request.item', 'search_read',
                    [[('sign_request_id', '=', request_id), ('role_id', '=', client_role_id)]],
                    {'fields': ['access_token']})
    if items:
        sign_url = f'{ODOO_URL}/sign/document/{request_id}/{items[0]["access_token"]}'

    return request_id, sign_url


def odoo_connect():
    common = xmlrpc.client.ServerProxy(f'{ODOO_URL}/xmlrpc/2/common')
    uid = common.authenticate(ODOO_DB, ODOO_USER, ODOO_API_KEY, {})
    models = xmlrpc.client.ServerProxy(f'{ODOO_URL}/xmlrpc/2/object')
    return uid, models


@app.get('/generate', response_class=HTMLResponse)
def generate(order_id: int = Query(...), key: str = Query(...)):
    if key != SERVICE_KEY:
        raise HTTPException(status_code=401, detail='Unauthorized')

    uid, models = odoo_connect()

    def call(model, method, args, kw={}):
        return models.execute_kw(ODOO_DB, uid, ODOO_API_KEY, model, method, args, kw)

    orders = call('sale.order', 'read', [[order_id]], {'fields': [
        'name', 'partner_id', 'amount_total', 'amount_untaxed', 'amount_tax', 'order_line',
        'x_studio_adresa_realizace', 'x_korespondencni_adresa', 'x_studio_popis_dila',
        'x_studio_zaloha_kc', 'x_studio_termin_zalohy_2',
        'x_studio_doplatek_kc', 'x_studio_termin_dokonceni_2',
        'x_studio_stavebni_pripravenost', 'x_studio_datum_podpisu_smlouvy',
        'x_studio_float_field_45q_1jsh2tmcd', 'x_studio_vyse_dotace_kc',
        'x_studio_cena_po_odecteni_dotace',
    ]})
    if not orders:
        raise HTTPException(status_code=404, detail=f'Order {order_id} not found')
    order = orders[0]

    partner = call('res.partner', 'read', [[order['partner_id'][0]]], {'fields': [
        'name', 'street', 'zip', 'city', 'email', 'phone',
    ]})[0]

    lines = call('sale.order.line', 'read', [order['order_line']], {'fields': [
        'product_id', 'name', 'product_uom_qty', 'product_uom_id',
        'price_unit', 'price_subtotal', 'discount', 'display_type', 'is_downpayment',
    ]})

    pdf_bytes = generate_contract(order, partner, lines)

    filename = f"Smlouva_{order['name']}.pdf"
    call('ir.attachment', 'create', [{
        'name': filename,
        'res_model': 'sale.order',
        'res_id': order_id,
        'type': 'binary',
        'datas': base64.b64encode(pdf_bytes).decode(),
        'mimetype': 'application/pdf',
    }])

    odoo_order_url = f'{ODOO_URL}/odoo/sales/{order_id}'

    return f"""<!doctype html>
<html><head><meta charset="utf-8"><title>Smlouva vygenerována</title></head>
<body style="font-family:Arial,sans-serif;text-align:center;padding:60px;color:#333;background:#f9f9f9;">
  <div style="background:#fff;border-radius:8px;padding:40px;max-width:480px;margin:auto;box-shadow:0 2px 8px rgba(0,0,0,.1);">
    <div style="font-size:56px;margin-bottom:12px;">&#10003;</div>
    <h2 style="margin:0 0 12px;">Smlouva vygenerována</h2>
    <p style="color:#888;font-size:13px;">Přesměrování zpět do Odoo&hellip;</p>
  </div>
  <script>
    try {{
      if (window.opener) {{
        window.opener.location.href = '{odoo_order_url}';
        window.close();
      }} else {{
        window.location.href = '{odoo_order_url}';
      }}
    }} catch(e) {{
      window.location.href = '{odoo_order_url}';
    }}
  </script>
</body></html>"""


def _form_page(ctx):
    """HTML of the order form; ctx['mode'] == 'dodatek' turns it into the dodatek form."""
    order_id, order_name, key, test = ctx['order_id'], ctx['order_name'], ctx['key'], ctx['test']
    partner_name, partner_street, partner_zip = ctx['partner_name'], ctx['partner_street'], ctx['partner_zip']
    partner_city, partner_email, partner_phone = ctx['partner_city'], ctx['partner_email'], ctx['partner_phone']
    partner_dob, zastavena_plocha = ctx['partner_dob'], ctx['zastavena_plocha']
    remaining_grant_k, draft_json = ctx['remaining_grant_k'], ctx['draft_json']

    import html as _html
    dodatek = ctx['mode'] == 'dodatek'
    page_title = 'Dodatek ke smlouvě' if dodatek else 'Nová objednávka'
    heading = f'Dodatek ke smlouvě o dílo {order_name}' if dodatek else 'Nová objednávka'
    form_action = '/dodatek-form' if dodatek else '/order-form'
    submit_label = 'Vytvořit dodatek' if dodatek else 'Vytvořit objednávku'
    only_order = ' class="hidden"' if dodatek else ''
    dodatek_block = ''
    if dodatek:
        dodatek_block = f"""
    <div style="padding:10px 14px;background:#f3f6fb;border:1px solid #c9d6ea;border-radius:6px;margin-bottom:20px;font-size:13px;color:#33475b;">
      Dodatek mění cenu, položky a platební podmínky smlouvy <strong>{_html.escape(order_name)}</strong>.
      Formulář je předvyplněn podle smlouvy; objednávka v Odoo se nemění.
      <div style="margin-top:10px;">
        <label for="smlouva_datum" style="font-size:12px;color:#666;">Datum uzavření původní smlouvy</label>
        <input type="text" name="smlouva_datum" id="smlouva_datum" value="{_html.escape(ctx.get('smlouva_datum') or '')}"
               placeholder="DD.MM.RRRR" oninput="checkSubmit()">
      </div>
    </div>"""

    return f"""<!doctype html>
<html lang="cs">
<head>
  <meta charset="utf-8">
  <title>{page_title}</title>
  <style>
    *, *::before, *::after {{ box-sizing: border-box; }}
    body {{ font-family: Arial, sans-serif; background: #f5f5f5; color: #333; margin: 0; padding: 20px; }}
    .card {{ background: #fff; border-radius: 8px; padding: 32px; max-width: 580px; margin: auto; box-shadow: 0 2px 8px rgba(0,0,0,.12); }}
    h2 {{ margin: 0 0 4px; font-size: 20px; }}
    .subtitle {{ color: #888; font-size: 13px; margin-bottom: 28px; }}
    .field-label {{ font-weight: bold; font-size: 14px; margin: 20px 0 8px; display: block; }}
    .options {{ display: flex; gap: 8px; flex-wrap: wrap; }}
    .opt-wrap {{ position: relative; }}
    .opt-wrap input[type=radio], .opt-wrap input[type=checkbox] {{ position: absolute; opacity: 0; width: 0; height: 0; }}
    .opt-btn {{ display: inline-block; padding: 8px 18px; border: 2px solid #ddd; border-radius: 6px; cursor: pointer; font-size: 14px; transition: border-color .15s, background .15s; user-select: none; }}
    .opt-wrap input[type=radio]:checked ~ .opt-btn, .opt-wrap input[type=checkbox]:checked ~ .opt-btn {{ border-color: #c8a840; background: #fdf8ea; }}
    .opt-btn:hover {{ border-color: #c8a840; }}
    .type-section {{ padding-left: 14px; margin-top: 16px; border-left: 4px solid #c8a840; border-radius: 0 6px 6px 0; padding: 12px 14px; }}
    #roof-section    {{ border-left-color: #c8673a; background: rgba(200, 103, 58, 0.06); }}
    #ceiling-section {{ border-left-color: #3a7fc8; background: rgba(58, 127, 200, 0.06); }}
    #sikminy-section {{ border-left-color: #0ea5e9; background: rgba(14, 165, 233, 0.06); }}
    #windows-section {{ border-left-color: #3aaa6e; background: rgba(58, 170, 110, 0.06); }}
    input[type=number] {{ width: 100%; padding: 9px 12px; border: 1px solid #ddd; border-radius: 6px; font-size: 15px; margin-top: 2px; }}
    .preview {{ background: #f9f9f9; border: 1px solid #eee; border-radius: 6px; padding: 16px 20px; margin-top: 20px; font-size: 14px; }}
    .preview-row {{ display: flex; justify-content: space-between; margin-bottom: 6px; }}
    .preview-row.grant {{ color: #2a7a3e; font-weight: 500; }}
    .preview-row.sub {{ font-size: 13px; color: #666; padding-left: 14px; margin-bottom: 2px; }}
    .preview-row.total {{ font-weight: bold; font-size: 15px; border-top: 1px solid #ddd; padding-top: 10px; margin-top: 6px; margin-bottom: 0; }}
    .split-note {{ font-size: 12px; color: #888; margin-top: 6px; }}
    button[type=submit] {{ width: 100%; margin-top: 28px; padding: 13px; font-size: 15px; background: #c8a840; color: #fff; border: none; border-radius: 6px; cursor: pointer; font-weight: bold; }}
    button[type=submit]:hover {{ background: #b5942e; }}
    button[type=submit]:disabled {{ background: #ccc; cursor: default; }}
    #missing-list {{ margin-top: 20px; padding: 12px 16px; background: #fff8f0; border: 1px solid #f0d8b0; border-radius: 6px; font-size: 13px; color: #7a4f00; }}
    #missing-list ul {{ margin: 6px 0 0; padding-left: 18px; }}
    #missing-list li {{ margin-bottom: 3px; }}
    .hidden {{ display: none !important; }}
    .grant-info {{ font-size: 13px; color: #555; margin-top: 4px; }}
    input[type=text], input[type=email], input[type=tel], input[type=date] {{ width: 100%; padding: 9px 12px; border: 1px solid #ddd; border-radius: 6px; font-size: 15px; margin-top: 2px; }}
    .field-label-row {{ display: flex; align-items: center; justify-content: space-between; margin: 20px 0 8px; }}
    .field-label-row .field-label {{ margin: 0; }}
    .edit-toggle-btn {{ font-size: 12px; padding: 3px 10px; border: 1px solid #ccc; border-radius: 4px; background: #f5f5f5; color: #666; cursor: pointer; white-space: nowrap; }}
    .edit-toggle-btn.active {{ background: #fff8e1; border-color: #c8a840; color: #7a5c00; }}
    textarea[readonly], input[type=text][readonly] {{ background: #f9f9f9; color: #555; cursor: default; }}
    .grant-status {{ display: flex; align-items: center; justify-content: space-between; gap: 10px; padding: 10px 14px; background: #f0f8f0; border: 1px solid #c8e6c9; border-radius: 6px; margin-top: 6px; font-size: 14px; }}
    .grant-status.off {{ background: #f5f5f5; border-color: #ddd; }}
    .grant-status button {{ font-size: 13px; padding: 4px 12px; border: 1px solid #bbb; border-radius: 4px; background: #fff; cursor: pointer; }}
    #grant-choice {{ position: fixed; inset: 0; background: rgba(0,0,0,.45); display: flex; align-items: center; justify-content: center; padding: 16px; z-index: 1000; }}
    #grant-choice .gc-box {{ background: #fff; border-radius: 10px; padding: 28px 24px; max-width: 420px; width: 100%; text-align: center; box-shadow: 0 8px 30px rgba(0,0,0,.25); }}
    #grant-choice h2 {{ margin: 0 0 6px; font-size: 20px; }}
    #grant-choice p {{ margin: 0 0 20px; color: #555; font-size: 14px; }}
    #grant-choice .gc-btns {{ display: flex; gap: 12px; flex-wrap: wrap; }}
    #grant-choice .gc-btns button {{ flex: 1 1 140px; padding: 14px 10px; font-size: 16px; font-weight: 600; border-radius: 6px; cursor: pointer; border: 2px solid #2a7a3e; }}
    #grant-choice .gc-yes {{ background: #2a7a3e; color: #fff; }}
    #grant-choice .gc-no {{ background: #fff; color: #2a7a3e; }}
  </style>
</head>
<body>
<div id="grant-choice" class="hidden">
  <div class="gc-box">
    <h2>Zakázka s dotací?</h2>
    <p>Čerpá zákazník dotaci NZÚ?</p>
    <div class="gc-btns">
      <button type="button" class="gc-yes" onclick="setGrantMode(true)">S dotací NZÚ</button>
      <button type="button" class="gc-no" onclick="setGrantMode(false)">Bez dotace</button>
    </div>
  </div>
</div>
<div class="card">
  <div style="display:flex;align-items:flex-start;justify-content:space-between;gap:12px;flex-wrap:wrap;margin-bottom:4px;">
    <div>
      <h2 style="margin:0 0 2px;">{heading}</h2>
      <div class="subtitle" style="margin-bottom:0;">{partner_name} &middot; {order_name}</div>
    </div>
    <div style="display:flex;gap:8px;flex-wrap:wrap;flex-shrink:0;margin-top:4px;">
      <button type="button" id="nabidka-save-btn" onclick="saveNabidka()"{only_order}
              style="font-size:13px;padding:7px 14px;border:1px solid #c8a840;border-radius:6px;background:#fffbf0;color:#7a5c00;cursor:pointer;white-space:nowrap;">&#128190; Uložit jako nabídku</button>
      <button type="button" onclick="openHistoryOverlay()"
              style="font-size:13px;padding:7px 14px;border:1px solid #c8a840;border-radius:6px;background:#fffbf0;color:#7a5c00;cursor:pointer;white-space:nowrap;">&#128203; {'Načíst šablonu' if dodatek else 'Načíst nabídku'}</button>
    </div>
  </div>
  <div id="nabidka-banner" class="hidden"
       style="margin:12px 0 4px;padding:10px 14px;border:1px solid #c8e6c9;border-radius:6px;font-size:13px;line-height:1.45;"></div>
  {'<div style="background:#c00;color:#fff;font-size:12px;font-weight:bold;text-align:center;padding:4px 8px;border-radius:4px;margin-bottom:12px;">TEST REŽIM — podpis jde Tomáši Najmanovi</div>' if test else ''}

  <form method="post" action="{form_action}" id="mainForm">
    <input type="hidden" name="order_id" value="{order_id}">
    <input type="hidden" name="key" value="{key}">
    <input type="hidden" name="test" value="{test}">
    <input type="hidden" name="eligible_roof"        id="inp_elig_roof"    value="0">
    <input type="hidden" name="eligible_ceiling"     id="inp_elig_ceiling" value="0">
    <input type="hidden" name="discount_pct_roof"    id="inp_disc_roof"    value="0">
    <input type="hidden" name="discount_pct_ceiling" id="inp_disc_ceiling" value="0">
    <input type="hidden" name="grant_amount"         id="inp_grant_amount" value="0">
    <input type="hidden" name="eligible_sikminy"    id="inp_elig_sikminy" value="0">
    <input type="hidden" name="okna_items" id="inp_okna_items" value="[]">
    <input type="hidden" name="okna_prace" id="inp_okna_prace" value="">
    <input type="hidden" name="custom_items" id="inp_custom_items" value="[]">
    <input type="hidden" name="grant_enabled_val" id="inp_grant_enabled_val" value="1">
    <input type="hidden" name="remaining_grant_k_val" id="inp_remaining_grant_k_val" value="">
    <input type="hidden" name="termin_days_val" id="inp_termin_days_val" value="">
    <input type="hidden" name="termin_cond_val" id="inp_termin_cond_val" value="">
    <input type="hidden" name="termin_dokonceni_manual" id="inp_termin_dokonceni_manual" value="">
    <input type="hidden" name="popis_dila_manual" id="inp_popis_dila_manual" value="">
    <input type="hidden" name="stavebni_pripravenost_manual" id="inp_stavebni_pripravenost_manual" value="">

    {dodatek_block}
    <span class="field-label">Kontakt</span>
    <div style="display:grid;gap:8px;margin-bottom:20px;">
      <div>
        <label style="font-size:12px;color:#888;">Jméno klienta</label>
        <input type="text" name="client_name" id="inp_client_name" value="{partner_name}" placeholder="Jméno klienta" oninput="calc()" required>
      </div>
      <div>
        <label style="font-size:12px;color:#888;">Ulice</label>
        <input type="text" name="client_street" value="{partner_street}" placeholder="Ulice a číslo popisné">
      </div>
      <div style="display:grid;grid-template-columns:110px 1fr;gap:8px;">
        <div>
          <label style="font-size:12px;color:#888;">PSČ</label>
          <input type="text" name="client_zip" value="{partner_zip}" placeholder="PSČ">
        </div>
        <div>
          <label style="font-size:12px;color:#888;">Město</label>
          <input type="text" name="client_city" value="{partner_city}" placeholder="Město">
        </div>
      </div>
      <div>
        <label style="font-size:12px;color:#888;">E-mail klienta</label>
        <input type="email" name="client_email" value="{partner_email}" placeholder="E-mail klienta" required onchange="checkSubmit()">
      </div>
      <div>
        <label style="font-size:12px;color:#888;">Telefon</label>
        <input type="tel" name="client_phone" id="client_phone" value="{partner_phone}" placeholder="Telefon klienta" required onchange="checkSubmit()">
      </div>
      <div>
        <label style="font-size:12px;color:#888;">Datum narození</label>
        <input type="text" name="client_dob" value="{partner_dob}" placeholder="DD.MM.RRRR" required onchange="checkSubmit()">
      </div>
      <div style="margin-top:4px;">
        <div style="display:flex;align-items:center;gap:10px;">
          <input type="checkbox" id="kor_same" name="kor_same" value="1" checked
                 onchange="document.getElementById('kor-custom').classList.toggle('hidden',this.checked)"
                 style="width:18px;height:18px;cursor:pointer;accent-color:#c8a840;">
          <label for="kor_same" style="font-size:14px;cursor:pointer;">Korespondenční adresa se shoduje s adresou trvalého bydliště</label>
        </div>
        <div id="kor-custom" class="hidden" style="margin-top:8px;">
          <span class="field-label">Korespondenční adresa</span>
          <input type="text" name="korespondencni_adresa" id="korespondencni_adresa" placeholder="Ulice, PSČ Město">
        </div>
      </div>
      <div{only_order} style="margin-top:4px;">
        <div style="display:flex;align-items:center;gap:10px;">
          <input type="checkbox" id="addr_same" name="addr_same" value="1" checked
                 onchange="document.getElementById('addr-custom').classList.toggle('hidden',this.checked)"
                 style="width:18px;height:18px;cursor:pointer;accent-color:#c8a840;">
          <label for="addr_same" style="font-size:14px;cursor:pointer;">Adresa realizace se shoduje s adresou trvalého bydliště</label>
        </div>
        <div id="addr-custom" class="hidden" style="margin-top:8px;">
          <span class="field-label">Adresa realizace</span>
          <input type="text" name="adresa_realizace" id="adresa_realizace" placeholder="Ulice, PSČ Město">
        </div>
      </div>
      <input type="checkbox" id="grant_enabled" checked onchange="calc()" class="hidden">
      <div id="grant-status" class="grant-status">
        <span id="grant-status-text"></span>
        <button type="button" onclick="openGrantChoice()">Změnit</button>
      </div>
    </div>

    <span class="field-label">Typ práce</span>
    <div class="options">
      <label class="opt-wrap"><input type="checkbox" name="has_roof"    id="chk_roof"    onchange="onTypesChange()"><span class="opt-btn">Střecha</span></label>
      <label class="opt-wrap"><input type="checkbox" name="has_ceiling" id="chk_ceiling" onchange="onTypesChange()"><span class="opt-btn">Strop</span></label>
      <label class="opt-wrap"><input type="checkbox" name="has_sikminy" id="chk_sikminy" onchange="onTypesChange()"><span class="opt-btn">Šikminy</span></label>
      <label class="opt-wrap"><input type="checkbox" name="has_windows" id="chk_windows" onchange="onTypesChange()"><span class="opt-btn">Okna a dveře</span></label>
    </div>

    <div id="roof-section" class="hidden type-section">
      <span class="field-label">Materiál — Střecha</span>
      <div class="options">
        <label class="opt-wrap"><input type="radio" name="material_roof" value="thermofloc" onchange="calc()"><span class="opt-btn">Thermofloc</span></label>
        <label class="opt-wrap"><input type="radio" name="material_roof" value="supafil" onchange="calc()"><span class="opt-btn">SUPAFIL LOFT PRO</span></label>
        <label class="opt-wrap"><input type="radio" name="material_roof" value="strikana" onchange="calc()"><span class="opt-btn">Stříkaná izolace</span></label>
      </div>
      <span class="field-label">Tloušťka izolace (cm)</span>
      <input type="number" name="thickness_roof" id="thickness_roof" min="1" step="1" placeholder="30" oninput="updatePopisDila()">
      <span class="field-label">Plocha střechy (m²)</span>
      <input type="number" name="qty_m2_roof" id="qty_m2_roof" value="{zastavena_plocha}" min="1" step="1" oninput="calc(); updatePopisDila()">
      <span class="field-label">Doplňkové práce</span>
      <div class="options">
        <label class="opt-wrap"><input type="checkbox" name="extra_5000a" value="1" onchange="selectExtra5000(this)"><span class="opt-btn">Otevření a zavření falcované střechy</span></label>
        <label class="opt-wrap"><input type="checkbox" name="extra_5000b" value="1" onchange="selectExtra5000(this)"><span class="opt-btn">Otevření a zavření PVC folie</span></label>
        <label class="opt-wrap"><input type="checkbox" name="extra_5000c" value="1" onchange="selectExtra5000(this)"><span class="opt-btn">Otevření a zavření lepenkové střechy</span></label>
      </div>
    </div>

    <div id="ceiling-section" class="hidden type-section">
      <span class="field-label">Materiál — Strop</span>
      <div class="options">
        <label class="opt-wrap"><input type="radio" name="material_ceiling" value="thermofloc" onchange="calc()"><span class="opt-btn">Thermofloc</span></label>
        <label class="opt-wrap"><input type="radio" name="material_ceiling" value="supafil" onchange="calc()"><span class="opt-btn">SUPAFIL LOFT PRO</span></label>
        <label class="opt-wrap"><input type="radio" name="material_ceiling" value="strikana" onchange="calc()"><span class="opt-btn">Stříkaná izolace</span></label>
      </div>
      <span class="field-label">Tloušťka izolace (cm)</span>
      <input type="number" name="thickness_ceiling" id="thickness_ceiling" min="1" step="1" value="25" oninput="updatePopisDila()">
      <span class="field-label">Plocha stropu (m²)</span>
      <input type="number" name="qty_m2_ceiling" id="qty_m2_ceiling" value="{zastavena_plocha}" min="1" step="1" oninput="calc(); updatePopisDila()">
      <span class="field-label">Konstrukce pochozí plochy (m²)</span>
      <input type="number" name="qty_5100" id="qty_5100" min="0" step="1" placeholder="nezahrnout" oninput="calc(); updatePopisDila()">
      <span class="field-label">Konstrukce revizní lávky (m)</span>
      <input type="number" name="qty_5101" id="qty_5101" min="0" step="1" placeholder="nezahrnout" oninput="calc(); updatePopisDila()">
    </div>

    <div id="sikminy-section" class="hidden type-section">
      <span class="field-label">Materiál — Šikminy</span>
      <div class="options">
        <label class="opt-wrap"><input type="radio" name="material_sikminy" value="thermofloc" onchange="calc()"><span class="opt-btn">Thermofloc</span></label>
        <label class="opt-wrap"><input type="radio" name="material_sikminy" value="supafil" onchange="calc()"><span class="opt-btn">SUPAFIL LOFT PRO</span></label>
        <label class="opt-wrap"><input type="radio" name="material_sikminy" value="strikana" onchange="calc()"><span class="opt-btn">Stříkaná izolace</span></label>
      </div>
      <span class="field-label">Tloušťka izolace (cm)</span>
      <input type="number" name="thickness_sikminy" id="thickness_sikminy" min="1" step="1" value="35" oninput="updatePopisDila()">
      <span class="field-label">Plocha šikminy (m²)</span>
      <input type="number" name="qty_m2_sikminy" id="qty_m2_sikminy" min="1" step="1" placeholder="" oninput="calc(); updatePopisDila()">
    </div>

{OKNA_HTML}

    <span class="field-label" style="margin-top:20px;">Vlastní položky</span>
    <div id="custom-items-list" style="margin-bottom:8px;"></div>
    <button type="button" onclick="addCustomItem()"
            style="font-size:13px;padding:6px 14px;border:1px dashed #aaa;border-radius:6px;background:#fafafa;cursor:pointer;width:100%;margin-bottom:16px;">
      + Přidat vlastní položku
    </button>

    <div id="grant-remaining">
      <span class="field-label">Zbývající dotace (Kč)</span>
      <input type="number" id="remaining_grant_k" value="{remaining_grant_k}" min="0" step="1000" oninput="calc()" placeholder="bez omezení">
    </div>

    <div id="preview" class="preview hidden">
      <div class="preview-row"><span>Cena bez slevy</span><span id="pv-base">—</span></div>
      <div class="preview-row sub hidden" id="pv-windows-row"><span>z toho okna a dveře celkem</span><span id="pv-windows">—</span></div>
      <div class="preview-row sub hidden" id="pv-komb-row"><span>sleva na okna a dveře za kombinaci s izolací</span><span id="pv-komb">—</span></div>
      <div class="preview-row hidden" id="pv-rate-roof-row"><span>Efektivní cena / m² — Střecha</span><span id="pv-rate-roof">—</span></div>
      <div class="preview-row hidden" id="pv-rate-ceil-row"><span>Efektivní cena / m² — Strop</span><span id="pv-rate-ceil">—</span></div>
      <div class="preview-row hidden" id="pv-rate-sikminy-row"><span>Efektivní cena / m² — Šikminy</span><span id="pv-rate-sikminy">—</span></div>
      <div class="preview-row hidden" id="pv-disc-row"><span>Sleva</span><span id="pv-disc">—</span></div>
      <div class="preview-row grant hidden" id="pv-grant-row"><span>Náklady pokryté dotací</span><span id="pv-grant">—</span></div>
      <div class="preview-row hidden" id="pv-client-row"><span>Náklady k uhrazení</span><span id="pv-client">—</span></div>
      <div class="preview-row hidden" id="pv-pochozi-row"><span>Pochozí plocha / lávka</span><span id="pv-pochozi">—</span></div>
      <div class="preview-row hidden" id="pv-custom-row"><span>Vlastní položky</span><span id="pv-custom">—</span></div>
      <div class="preview-row total"><span>Celkem k úhradě</span><span id="pv-total">—</span></div>
      <div class="preview-row hidden" id="pv-zaloha-row"><span id="pv-zaloha-label">Záloha</span><span id="pv-zaloha">—</span></div>
      <div class="preview-row hidden" id="pv-doplatek-row"><span id="pv-doplatek-label">Doplatek</span><span id="pv-doplatek">—</span></div>
    </div>

    <div id="split-section" class="hidden">
      <span class="field-label">Záloha / doplatek</span>
      <div class="options" id="split-opts">
        <label class="opt-wrap hidden" id="split-80-20"><input type="radio" name="split" value="80-20" onchange="calc();updateTermin()"><span class="opt-btn">80 / 20</span></label>
        <label class="opt-wrap"><input type="radio" name="split" value="60-40" onchange="calc();updateTermin()"><span class="opt-btn">60 / 40</span></label>
        <label class="opt-wrap"><input type="radio" name="split" value="20-80" onchange="calc();updateTermin()"><span class="opt-btn">20 / 80</span></label>
        <label class="opt-wrap"><input type="radio" name="split" value="0-100" onchange="calc();updateTermin()"><span class="opt-btn">Bez zálohy</span></label>
      </div>
      <div class="split-note" id="split-note"></div>
    </div>

    <div id="termin-zalohy-section" class="hidden">
      <span class="field-label" style="margin-top:20px;">Záloha splatná do 14 dnů ode dne</span>
      <div class="options">
        <label class="opt-wrap"><input type="radio" name="termin_zalohy_2" value="podepsání objednávky" onchange="checkSubmit()"><span class="opt-btn">podepsání objednávky</span></label>
        <label class="opt-wrap"><input type="radio" name="termin_zalohy_2" value="obdržení dotace" onchange="checkSubmit()"><span class="opt-btn">obdržení dotace</span></label>
      </div>
    </div>

    <div id="termin-section" class="hidden">
      <div class="field-label-row" style="margin-top:20px;">
        <span class="field-label">Termín dokončení</span>
        <button type="button" id="edit-btn-termin_dokonceni" class="edit-toggle-btn" onclick="toggleManual('termin_dokonceni', updateTermin)" title="Upravit ručně">✎ Upravit</button>
      </div>
      <div class="options">
        <label class="opt-wrap"><input type="radio" name="termin_days" value="45" onchange="updateTermin()"><span class="opt-btn">45 dní</span></label>
        <label class="opt-wrap"><input type="radio" name="termin_days" value="90" onchange="updateTermin()"><span class="opt-btn">90 dní</span></label>
        <label class="opt-wrap"><input type="radio" name="termin_days" value="150" onchange="updateTermin()"><span class="opt-btn">150 dní</span></label>
      </div>
      <div id="termin-cond" class="hidden" style="margin-top:8px;">
        <div class="options">
          <label class="opt-wrap"><input type="radio" name="termin_cond" value="podpis" onchange="updateTermin()"><span class="opt-btn">od podpisu smlouvy</span></label>
          <label class="opt-wrap"><input type="radio" name="termin_cond" value="dotace" onchange="updateTermin()"><span class="opt-btn">od schválení dotace</span></label>
        </div>
      </div>
      <input type="text" name="termin_dokonceni" id="termin_dokonceni" readonly style="margin-top:8px; width:100%; padding:9px 12px; border:1px solid #ddd; border-radius:6px; font-size:14px;" placeholder="Termín bude sestaven po výběru výše">
    </div>

    <div{only_order} style="margin-top:20px;border-top:1px solid #eee;padding-top:20px;">
      <div class="field-label-row">
        <span class="field-label">Popis díla</span>
        <button type="button" id="edit-btn-popis_dila" class="edit-toggle-btn" onclick="toggleManual('popis_dila', updatePopisDila)" title="Upravit ručně">✎ Upravit</button>
      </div>
      <textarea name="popis_dila" id="popis_dila" rows="5" readonly
                style="width:100%;padding:9px 12px;border:1px solid #ddd;border-radius:6px;font-size:14px;resize:vertical;font-family:inherit;"></textarea>
      <div id="stavebni-section" class="hidden">
        <div class="field-label-row" style="margin-top:20px;">
          <span class="field-label">Stavební připravenost</span>
          <button type="button" id="edit-btn-stavebni_pripravenost" class="edit-toggle-btn" onclick="toggleManual('stavebni_pripravenost', updateStavebni)" title="Upravit ručně">✎ Upravit</button>
        </div>
        <textarea name="stavebni_pripravenost" id="stavebni_pripravenost" rows="6" readonly
                  style="width:100%;padding:9px 12px;border:1px solid #ddd;border-radius:6px;font-size:14px;resize:vertical;font-family:inherit;"></textarea>
      </div>
    </div>


    <div id="missing-list" class="hidden"></div>
    <button type="submit" id="submitBtn" disabled>{submit_label}</button>
  </form>
</div>
<script>
const IS_DODATEK = {'true' if dodatek else 'false'};
const GRANT_RATE = {{roof: 2000, ceiling: 750, windows: 8000}};
const LISTED    = {{roof: 2002, ceiling: 751}};
const OKNA_CENIK = {OKNA_CENIK_JSON};
{OKNA_JS}

const _manualFields = new Set();
function toggleManual(fieldId, autoFn) {{
  const field = document.getElementById(fieldId);
  const btn   = document.getElementById('edit-btn-' + fieldId);
  if (_manualFields.has(fieldId)) {{
    if (!confirm('Va\u0161e \u00fapravy budou ztraceny a pole bude znovu vypln\u011bno automaticky. Pokra\u010dovat?')) return;
    _manualFields.delete(fieldId);
    field.readOnly = true;
    btn.classList.remove('active');
    btn.textContent = '\u270e Upravit';
    if (autoFn) autoFn();
  }} else {{
    _manualFields.add(fieldId);
    field.readOnly = false;
    btn.classList.add('active');
    btn.textContent = '\u21a9 Obnovit automatick\u00e9 vypl\u0148ov\u00e1n\u00ed';
    field.focus();
  }}
}}

const _STRIKANA_TEXT = 'Stavebn\u00ed prostor bude kv\u016fli zamezen\u00ed pr\u016fvanu uzav\u0159en a vytopen minim\u00e1ln\u011b na teplotu 17\u00b0C. M\u00edsta uvnit\u0159 stavebn\u00edho prostoru, jen\u017e nesm\u00ed b\u00fdt zne\u010di\u0161t\u011bna aplika\u010dn\u00ed chemi\u00ed, budou objednatelem zakryta, v p\u0159\u00edpad\u011b venkovn\u00ed aplikace objednatel proti p\u0159\u00edpadn\u00e9mu zne\u010di\u0161t\u011bn\u00ed zaji\u0161t\u00ed okol\u00ed v dosahu cca 100 m. Objednatel zaji\u0161t\u00ed, aby okolo kom\u00ednov\u00e9ho t\u011blesa byla neho\u0159lav\u00e1 vrstva v minim\u00e1ln\u00ed tlou\u0161\u0165ce 50 mm. S\u00e1drokartonov\u00e9 ro\u0161ty mus\u00ed b\u00fdt s ohledem na rezervu pro b\u011b\u017enou toleranci tlou\u0161\u0165ky PUR p\u011bny nav\u00fd\u0161eny o 3 cm. Objednatel mus\u00ed b\u011bhem pr\u016fb\u011bhu aplikace izolace zamezit vstupu nepovolan\u00fdch do stavebn\u00edch prostor\u016f.';
const _BASE_STAVEBNI = 'Stavební připravenost spočívá především ve vyklizení místa realizace.';

function selectExtra5000(el) {{
  if (el.checked) {{
    document.querySelectorAll('input[name=extra_5000a],input[name=extra_5000b],input[name=extra_5000c]').forEach(function(cb) {{
      if (cb !== el) cb.checked = false;
    }});
  }}
  updatePopisDila();
}}

function updateStavebni() {{
  if (_manualFields.has('stavebni_pripravenost')) return;
  const hasRoof    = document.getElementById('chk_roof').checked;
  const hasCeil    = document.getElementById('chk_ceiling').checked;
  const hasSikminy = document.getElementById('chk_sikminy').checked;
  const sec = document.getElementById('stavebni-section');
  sec.classList.toggle('hidden', !hasRoof && !hasCeil && !hasSikminy);
  if (!hasRoof && !hasCeil && !hasSikminy) return;
  const matRoof    = hasRoof    ? document.querySelector('input[name=material_roof]:checked')?.value    : '';
  const matCeil    = hasCeil    ? document.querySelector('input[name=material_ceiling]:checked')?.value : '';
  const matSikminy = hasSikminy ? document.querySelector('input[name=material_sikminy]:checked')?.value : '';
  const isStrikana = matRoof === 'strikana' || matCeil === 'strikana' || matSikminy === 'strikana';
  document.getElementById('stavebni_pripravenost').value =
    _BASE_STAVEBNI + (isStrikana ? ' ' + _STRIKANA_TEXT : '');
}}

const MAT_NAME = {{thermofloc: 'Thermofloc', supafil: 'SUPAFIL LOFT PRO', strikana: 'Stříkaná izolace'}};

function updatePopisDila() {{
  if (_manualFields.has('popis_dila')) return;
  const hasRoof    = document.getElementById('chk_roof').checked;
  const hasCeil    = document.getElementById('chk_ceiling').checked;
  const hasSikminy = document.getElementById('chk_sikminy').checked;
  const hasWinSec  = document.getElementById('chk_windows').checked;
  let oknaT = null;
  if (hasWinSec) {{ try {{ oknaT = oknaTotals(); }} catch (e) {{}} }}
  const hasDoors   = !!(oknaT && oknaT.hasDoors);
  const hasWin     = hasWinSec && !hasDoors || !!(oknaT && oknaT.hasWindows);
  if (!hasRoof && !hasCeil && !hasSikminy && !hasWinSec) return;

  // Title line
  const titleParts = [];
  if (hasRoof && hasCeil) titleParts.push('Zateplení střechy a stropu');
  else if (hasRoof) titleParts.push('Zateplení střechy');
  else if (hasCeil) titleParts.push('Zateplení stropu');
  if (hasSikminy) titleParts.push('zateplení šikmin');
  if (hasWin && hasDoors) titleParts.push('výměna oken a dveří');
  else if (hasDoors) titleParts.push('výměna dveří');
  else if (hasWin) titleParts.push('výměna oken');
  let title = titleParts[0] || '';
  if (titleParts.length > 1) title += ' a ' + titleParts.slice(1).join(' a ');
  title = title.charAt(0).toUpperCase() + title.slice(1);

  const lines = [title];

  if (hasRoof) {{
    const mat  = document.querySelector('input[name=material_roof]:checked')?.value || '';
    const qty  = document.getElementById('qty_m2_roof').value || '';
    const tEl  = document.getElementById('thickness_roof');
    const t    = tEl.value || tEl.placeholder || '30';
    if (mat && qty) {{
      lines.push('Na ploše střechy o výměře ' + qty + ' m² bude zhotovitelem aplikována tepelná izolace ' + (MAT_NAME[mat] || mat) + ' o minimální tloušťce ' + t + ' cm.');
    }}
    const is5000A = document.querySelector('input[name=extra_5000a]')?.checked;
    const is5000B = document.querySelector('input[name=extra_5000b]')?.checked;
    const is5000C = document.querySelector('input[name=extra_5000c]')?.checked;
    if (is5000A || is5000B || is5000C) {{
      const krytina = is5000A ? 'falcovaný plech' : is5000B ? 'PVC folie' : 'lepenka';
      lines.push('Jedná se o plochou střechu. Střešní krytina je ' + krytina + '. Zhotovitel do dutiny vstoupí otvorem, který ve střešní krytině vytvoří a po realizaci opět zapraví.');
    }}
  }}

  if (hasCeil) {{
    const mat = document.querySelector('input[name=material_ceiling]:checked')?.value || '';
    const qty = document.getElementById('qty_m2_ceiling').value || '';
    const t   = document.getElementById('thickness_ceiling').value || '25';
    if (mat && qty) {{
      lines.push('Na ploše stropu o výměře ' + qty + ' m² bude zhotovitelem aplikována tepelná izolace ' + (MAT_NAME[mat] || mat) + ' o minimální tloušťce ' + t + ' cm.');
    }}
    const q5100 = parseFloat(document.getElementById('qty_5100').value) || 0;
    if (q5100 > 0) lines.push('Na ploše ' + q5100 + ' m² bude nad izolací zhotovena pochozí plocha.');
    const q5101 = parseFloat(document.getElementById('qty_5101').value) || 0;
    if (q5101 > 0) lines.push('Zhotovitel postaví revizní lávku o délce ' + q5101 + ' m.');
  }}


  if (hasSikminy) {{
    const mat = document.querySelector('input[name=material_sikminy]:checked')?.value || '';
    const qty = document.getElementById('qty_m2_sikminy').value || '';
    const t   = document.getElementById('thickness_sikminy').value || '35';
    if (mat && qty) {{
      lines.push('Na ploše šikmin o výměře ' + qty + ' m² bude zhotovitelem aplikována tepelná izolace ' + (MAT_NAME[mat] || mat) + ' o minimální tloušťce ' + t + ' cm.');
    }}
  }}

  if (hasWinSec) {{
    const co = hasWin && hasDoors ? 'okna a dveře' : hasDoors ? 'dveře' : 'okna';
    lines.push('Cenová kalkulace na ' + co + ' je indikativní a může se lišit v závislosti na konkrétních požadavcích objednatele, které budou upřesněny při finálním zaměření před zadáním oken do výroby.');
  }}

  const body = lines.slice(1).join(' ');
  document.getElementById('popis_dila').value = lines[0] + (body ? '\\n' + body : '');
}}

function getRemK()  {{ const v = parseFloat(document.getElementById('remaining_grant_k').value); return isNaN(v) ? null : v; }}
function hasGrant() {{ return document.getElementById('grant_enabled').checked; }}

// With / without grant: chosen in a dialog when the order form opens (the old checkbox is hidden)
function updateGrantStatus() {{
  const on = hasGrant();
  const st = document.getElementById('grant-status');
  st.classList.toggle('off', !on);
  document.getElementById('grant-status-text').innerHTML = on ? 'Zakázka <b>s dotací NZÚ</b>' : 'Zakázka <b>bez dotace</b>';
  document.getElementById('grant-remaining').classList.toggle('hidden', !on);
}}
function setGrantMode(on) {{
  document.getElementById('grant_enabled').checked = on;
  document.getElementById('grant-choice').classList.add('hidden');
  updateGrantStatus();
  calc();
}}
function openGrantChoice() {{ document.getElementById('grant-choice').classList.remove('hidden'); }}
function getSplit() {{ return document.querySelector('input[name=split]:checked')?.value; }}
function fmt(n)     {{ return new Intl.NumberFormat('cs-CZ').format(Math.round(n)) + ' K\u010d'; }}

function roofMinRate(qty) {{
  if (qty <= 50) return 1000;
  if (qty >= 100) return 750;
  return 1000 + (750 - 1000) / (100 - 50) * (qty - 50);
}}

function ceilMinRate(qty) {{
  if (qty <= 50) return 1000;
  if (qty >= 90) return 750;
  return 1000 + (750 - 1000) / (90 - 50) * (qty - 50);
}}

function onTypesChange() {{
  const hasRoof    = document.getElementById('chk_roof').checked;
  const hasCeil    = document.getElementById('chk_ceiling').checked;
  const hasSikminy = document.getElementById('chk_sikminy').checked;
  const hasWin     = document.getElementById('chk_windows').checked;
  document.getElementById('roof-section').classList.toggle('hidden', !hasRoof);
  document.getElementById('ceiling-section').classList.toggle('hidden', !hasCeil);
  document.getElementById('sikminy-section').classList.toggle('hidden', !hasSikminy);
  document.getElementById('windows-section').classList.toggle('hidden', !hasWin);
  const anyType = hasRoof || hasCeil || hasSikminy || hasWin;
  document.getElementById('split-section').classList.toggle('hidden', !anyType);
  document.getElementById('termin-zalohy-section').classList.toggle('hidden', !anyType);
  document.getElementById('termin-section').classList.toggle('hidden', !anyType || IS_DODATEK);
  const winOnly = hasWin && !hasRoof && !hasCeil && !hasSikminy;
  document.getElementById('split-80-20').classList.toggle('hidden', !hasWin);
  document.querySelectorAll('#split-opts label:not(#split-80-20)').forEach(l => l.classList.toggle('hidden', winOnly));
  document.getElementById('split-note').textContent = winOnly ? 'Pro okna a dveře je vždy záloha 80 %, doplatek 20 %.' : '';
  calc();
  updateTermin();
  updateStavebni();
  updatePopisDila();
}}

function getSplitPct() {{
  const winOnly = document.getElementById('chk_windows').checked &&
                  !document.getElementById('chk_roof').checked &&
                  !document.getElementById('chk_ceiling').checked &&
                  !document.getElementById('chk_sikminy').checked;
  if (winOnly) return 80;
  const r = document.querySelector('input[name=split]:checked');
  if (!r) return null;
  return parseInt(r.value.split('-')[0], 10);
}}

function updateTermin() {{
  if (_manualFields.has('termin_dokonceni')) return;
  const daysEl = document.querySelector('input[name=termin_days]:checked');
  const days   = daysEl ? daysEl.value : '';
  const pct    = getSplitPct();
  const hasZaloha = pct !== null && pct > 0;
  const condEl = document.getElementById('termin-cond');
  condEl.classList.toggle('hidden', hasZaloha || !days);
  let auto = '';
  if (days) {{
    if (hasZaloha) {{
      auto = 'do ' + days + ' dnů od obdržení zálohové platby ve výši ' + pct + ' % z celkové ceny';
    }} else {{
      const condEl2 = document.querySelector('input[name=termin_cond]:checked');
      if (condEl2) {{
        const cond = condEl2.value === 'dotace' ? 'schválení dotace' : 'podpisu smlouvy';
        auto = 'do ' + days + ' dnů od ' + cond;
      }}
    }}
  }}
  const field = document.getElementById('termin_dokonceni');
  if (auto) field.value = auto;
}}

function addCustomItem() {{
  const row = document.createElement('div');
  row.className = 'custom-item-row';
  row.style.cssText = 'display:grid;grid-template-columns:1fr 80px 90px 120px 34px;gap:6px;margin-bottom:6px;align-items:center;';
  const iStyle = 'padding:8px 8px;border:1px solid #ddd;border-radius:6px;font-size:14px;width:100%;box-sizing:border-box;';
  row.innerHTML =
    '<input class="ci-desc" type="text" placeholder="Popis" oninput="calc()" style="' + iStyle + '">' +
    '<input class="ci-qty" type="number" min="0.01" step="0.01" placeholder="Mn." oninput="calc()" style="' + iStyle + 'text-align:right;">' +
    '<select class="ci-unit" onchange="calc()" style="' + iStyle + 'background:#fff;">' +
      '<option value="ks">ks</option>' +
      '<option value="m">m</option>' +
      '<option value="m2">m²</option>' +
    '</select>' +
    '<input class="ci-price" type="number" min="0" step="0.01" placeholder="Kč/jedn. bez DPH" oninput="calc()" style="' + iStyle + 'text-align:right;">' +
    '<button type="button" onclick="this.parentNode.remove();calc();" style="width:32px;height:32px;border:1px solid #ddd;border-radius:6px;background:#fff8f8;cursor:pointer;font-size:18px;color:#c00;padding:0;">×</button>';
  document.getElementById('custom-items-list').appendChild(row);
}}

function calc() {{
  window._lastTotal = 0;
  const hasRoof    = document.getElementById('chk_roof').checked;
  const hasCeil    = document.getElementById('chk_ceiling').checked;
  const hasSikminy = document.getElementById('chk_sikminy').checked;
  const hasWin     = document.getElementById('chk_windows').checked;
  if (!hasRoof && !hasCeil && !hasSikminy && !hasWin) {{ document.getElementById('preview').classList.add('hidden'); checkSubmit(); return; }}

  const qRoof    = hasRoof    ? (parseFloat(document.getElementById('qty_m2_roof').value)    || 0) : 0;
  const qCeil    = hasCeil    ? (parseFloat(document.getElementById('qty_m2_ceiling').value) || 0) : 0;
  const qSimkiny = hasSikminy ? (parseFloat(document.getElementById('qty_m2_sikminy').value) || 0) : 0;
  let okna = {{excl: 0, area: 0, count: 0}};
  if (hasWin) {{ try {{ okna = oknaTotals(); }} catch (e) {{}} }}
  const qWinTot  = okna.area;

  const lRoof    = LISTED.roof * qRoof, lCeil = LISTED.ceiling * qCeil;
  const lSimkiny = LISTED.roof * qSimkiny;
  const lWin     = Math.round(okna.excl * 1.12);  // windows & doors calculator, incl. VAT
  const lTotal   = lRoof + lCeil + lSimkiny + lWin;
  if (lTotal === 0) {{ document.getElementById('preview').classList.add('hidden'); checkSubmit(); return; }}

  const fRoof    = GRANT_RATE.roof * qRoof, fCeil = GRANT_RATE.ceiling * qCeil, fWin = GRANT_RATE.windows * qWinTot;
  const fSimkiny = GRANT_RATE.roof * qSimkiny;
  const fTot     = fRoof + fCeil + fSimkiny + fWin;

  const _firstName = ((document.getElementById('inp_client_name')?.value || '').trim().split(/\\s+/)[0] || '');
  const DOPRAVA = 100 + 21 * _firstName.length;
  let eRoof = 0, eCeil = 0, eSimkiny = 0, grantReceived = 0, floorHit = false, roofFloorHit = false, ceilFloorHit = false, sikminyFloorHit = false;
  if (!hasGrant()) {{
    eRoof    = hasRoof    ? Math.round(roofMinRate(qRoof)    * qRoof)    : 0;
    eCeil    = hasCeil    ? Math.round(ceilMinRate(qCeil)    * qCeil)    : 0;
    eSimkiny = hasSikminy ? Math.round(roofMinRate(qSimkiny) * qSimkiny) : 0;
    grantReceived = 0;
  }} else {{
    const remK = getRemK();
    grantReceived = remK !== null ? Math.min(fTot, remK) : fTot;
    if (fTot > 0) {{
      eRoof    = grantReceived * fRoof    / fTot;
      eCeil    = grantReceived * fCeil    / fTot;
      eSimkiny = grantReceived * fSimkiny / fTot;
    }}
    if (hasRoof && qRoof > 0) {{
      const minR = Math.round(roofMinRate(qRoof) * qRoof);
      if (eRoof < minR) {{ eRoof = minR; floorHit = true; roofFloorHit = true; }}
    }}
    if (hasCeil && qCeil > 0) {{
      if (hasRoof || hasSikminy) {{
        // Combined with Stecha/Sikminy: strop fully covered by grant, effective cost = 750 Kc/m2
        eCeil = Math.round(750 * qCeil);
      }} else {{
        const minC = Math.round(ceilMinRate(qCeil) * qCeil);
        if (eCeil < minC) {{ eCeil = minC; floorHit = true; ceilFloorHit = true; }}
      }}
    }}
    if (hasSikminy && qSimkiny > 0) {{
      const minS = Math.round(roofMinRate(qSimkiny) * qSimkiny);
      if (eSimkiny < minS) {{ eSimkiny = minS; floorHit = true; sikminyFloorHit = true; }}
    }}
    const ceilFloor = hasCeil && qCeil > 0 ? Math.round(ceilMinRate(qCeil) * qCeil) : 0;
    eRoof    = Math.min(eRoof,    lRoof);
    eCeil    = Math.min(eCeil,    Math.max(lCeil, ceilFloor));
    eSimkiny = Math.min(eSimkiny, lSimkiny);
  }}

  // eWin = listed price; grant reduces clientPays directly via grantReceived. Combined with insulation,
  // the windows get 5 000 / 10 000 Kč off (by the insulation's price per m² incl. VAT), as on the server.
  const insRates = [hasRoof && qRoof > 0 ? Math.round(eRoof) / qRoof : 0, hasCeil && qCeil > 0 ? Math.round(eCeil) / qCeil : 0,
                    hasSikminy && qSimkiny > 0 ? Math.round(eSimkiny) / qSimkiny : 0];
  let eWin = lWin;
  if (hasWin && lWin > 0) {{
    const kombSleva = oknaKombinaceSleva(insRates);
    if (kombSleva) {{ try {{ eWin = Math.round(oknaTotals(kombSleva).excl * 1.12); }} catch (e) {{}} }}
  }}
  document.getElementById('pv-komb').textContent = '− ' + fmt(lWin - eWin);
  document.getElementById('pv-komb-row').classList.toggle('hidden', eWin === lWin);
  const eTotal = eRoof + eCeil + eSimkiny + eWin;
  const grantUsed  = Math.min(grantReceived, eTotal);
  const clientPays = Math.max(DOPRAVA, eTotal + DOPRAVA - grantReceived);
  const dRoof  = lRoof > 0 ? Math.max(0, (1 - eRoof / lRoof)) * 100 : 0;
  const dCeil  = lCeil > 0 ? Math.max(0, (1 - eCeil / lCeil)) * 100 : 0;

  document.getElementById('inp_elig_roof').value    = Math.round(eRoof);
  document.getElementById('inp_elig_ceiling').value = Math.round(eCeil);
  document.getElementById('inp_elig_sikminy').value = Math.round(eSimkiny);
  document.getElementById('inp_disc_roof').value    = dRoof.toFixed(4);
  document.getElementById('inp_disc_ceiling').value = dCeil.toFixed(4);
  document.getElementById('inp_grant_amount').value = Math.round(grantUsed);

  const q5100 = hasCeil ? (parseFloat(document.getElementById('qty_5100').value) || 0) : 0;
  const q5101 = hasCeil ? (parseFloat(document.getElementById('qty_5101').value) || 0) : 0;
  // 750 Kč/m² incl. VAT (lávka 1 m = 0.625 m²); free part by the blown insulation area: 4 m² at 50 m² → 12 m² at 100 m² (as on the server)
  const pochoziEff = q5100 + q5101 * 0.625;
  const blownMat = k => ['thermofloc', 'supafil'].includes(document.querySelector('input[name=material_' + k + ']:checked')?.value);
  const blownM2 = (hasRoof && blownMat('roof') ? qRoof : 0) + (hasCeil && blownMat('ceiling') ? qCeil : 0) +
                  (hasSikminy && blownMat('sikminy') ? qSimkiny : 0);
  const freeM2 = blownM2 < 50 ? 0 : Math.round(Math.min(12, 4 + (blownM2 - 50) * 8 / 50) * 100) / 100;
  const pochoziFree = Math.min(freeM2, pochoziEff);
  const free5100 = Math.min(pochoziFree, q5100), free5101 = Math.round((pochoziFree - free5100) / 0.625 * 100) / 100;
  const pochoziPrice = Math.round(((q5100 - free5100) + (q5101 - free5101) * 0.625) * 750);
  document.getElementById('pv-pochozi').textContent = fmt(pochoziPrice) +
    (pochoziFree > 0 ? ' (' + String(Math.round(pochoziFree * 100) / 100).replace('.', ',') + ' m² zdarma)' : '');
  document.getElementById('pv-pochozi-row').classList.toggle('hidden', !hasCeil || (q5100 === 0 && q5101 === 0));

  let customTotal = 0;
  document.querySelectorAll('#custom-items-list .custom-item-row').forEach(function(row) {{
    const qty   = parseFloat(row.querySelector('.ci-qty').value)   || 0;
    const price = parseFloat(row.querySelector('.ci-price').value) || 0;
    customTotal += Math.round(qty * price * 1.12);
  }});
  document.getElementById('pv-custom-row').classList.toggle('hidden', customTotal === 0);
  if (customTotal > 0) document.getElementById('pv-custom').textContent = fmt(customTotal);

  const grandTotal = eTotal + DOPRAVA + pochoziPrice + customTotal;
  window._lastTotal = Math.round(grandTotal);
  const dTotal = lTotal > 0 ? Math.max(0, (1 - eTotal / lTotal)) * 100 : 0;
  document.getElementById('pv-disc').textContent = dTotal.toFixed(1) + ' %';
  document.getElementById('pv-disc-row').classList.toggle('hidden', dTotal < 0.5);

  const grantOn = hasGrant();
  document.getElementById('pv-base').textContent  = fmt(lTotal);
  document.getElementById('pv-windows').textContent = fmt(lWin);
  document.getElementById('pv-windows-row').classList.toggle('hidden', !hasWin || lWin === 0);
  document.getElementById('pv-total').textContent = fmt(grandTotal);
  document.getElementById('pv-grant-row').classList.toggle('hidden', !grantOn);
  document.getElementById('pv-client-row').classList.toggle('hidden', !grantOn);
  if (grantOn) {{
    document.getElementById('pv-grant').textContent  = fmt(grantReceived);
    document.getElementById('pv-client').textContent = fmt(clientPays + pochoziPrice);
  }}

  if (hasRoof && qRoof > 0) {{
    const el = document.getElementById('thickness_roof');
    if (!el.value) el.placeholder = (eRoof / qRoof) < 1500 ? '30' : '35';
  }}

  function showRate(rowId, valId, qty, elig, hit) {{
    const el = document.getElementById(rowId);
    if (qty > 0) {{
      const rate = Math.round(elig / qty);
      let txt = new Intl.NumberFormat('cs-CZ').format(rate) + ' K\u010d/m\u00b2';
      if (hit) {{ txt += ' \u2014 minim\u00e1ln\u00ed cena'; el.style.color = '#c8670a'; el.style.fontWeight = '600'; }}
      else {{ el.style.color = ''; el.style.fontWeight = ''; }}
      document.getElementById(valId).textContent = txt;
      el.classList.remove('hidden');
    }} else {{
      el.classList.add('hidden');
    }}
  }}
  showRate('pv-rate-roof-row',    'pv-rate-roof',    hasRoof    ? qRoof    : 0, eRoof,    roofFloorHit);
  showRate('pv-rate-ceil-row',    'pv-rate-ceil',    hasCeil    ? qCeil    : 0, eCeil,    ceilFloorHit);
  showRate('pv-rate-sikminy-row', 'pv-rate-sikminy', hasSikminy ? qSimkiny : 0, eSimkiny, sikminyFloorHit);

  const winOnly  = hasWin && !hasRoof && !hasCeil && !hasSikminy;
  const splitVal = winOnly ? '80-20' : (getSplit() || '');
  const splitBase = grandTotal;
  if (splitVal) {{
    const [a, b] = splitVal.split('-').map(Number);
    document.getElementById('pv-zaloha-label').textContent   = 'Z\u00e1loha (' + a + ' %)';
    document.getElementById('pv-doplatek-label').textContent = 'Doplatek (' + b + ' %)';
    document.getElementById('pv-zaloha').textContent         = fmt(Math.round(splitBase * a / 100));
    document.getElementById('pv-doplatek').textContent       = fmt(Math.round(splitBase * b / 100));
    document.getElementById('pv-zaloha-row').classList.remove('hidden');
    document.getElementById('pv-doplatek-row').classList.remove('hidden');
  }} else {{
    document.getElementById('pv-zaloha-row').classList.add('hidden');
    document.getElementById('pv-doplatek-row').classList.add('hidden');
  }}

  document.getElementById('preview').classList.remove('hidden');
  checkSubmit();
}}

function checkSubmit() {{
  const hasRoof    = document.getElementById('chk_roof').checked;
  const hasCeil    = document.getElementById('chk_ceiling').checked;
  const hasSikminy = document.getElementById('chk_sikminy').checked;
  const hasWin     = document.getElementById('chk_windows').checked;
  const missing = [];

  if (!hasRoof && !hasCeil && !hasSikminy && !hasWin) {{
    missing.push('Vyberte alespoň jednu kategorii (střecha, strop, šikminy, okna a dveře)');
  }} else {{
    const matRoof    = hasRoof    ? document.querySelector('input[name=material_roof]:checked')?.value    : 'ok';
    const matCeil    = hasCeil    ? document.querySelector('input[name=material_ceiling]:checked')?.value : 'ok';
    const matSikminy = hasSikminy ? document.querySelector('input[name=material_sikminy]:checked')?.value : 'ok';
    const qRoof    = hasRoof    ? (parseFloat(document.getElementById('qty_m2_roof').value)    || 0) : 1;
    const qCeil    = hasCeil    ? (parseFloat(document.getElementById('qty_m2_ceiling').value) || 0) : 1;
    const qSimkiny = hasSikminy ? (parseFloat(document.getElementById('qty_m2_sikminy').value) || 0) : 1;
    const oknaCount = hasWin ? oknaItems.length : 0;
    const winOnly  = hasWin && !hasRoof && !hasCeil && !hasSikminy;
    const split    = winOnly ? '80-20' : getSplit();
    const eTotal = parseFloat(document.getElementById('inp_elig_roof').value    || 0)
                 + parseFloat(document.getElementById('inp_elig_ceiling').value || 0)
                 + parseFloat(document.getElementById('inp_elig_sikminy').value || 0)
                 + oknaCount;
    const terminDays   = document.querySelector('input[name=termin_days]:checked');
    const terminZalohy2 = document.querySelector('input[name=termin_zalohy_2]:checked');
    const clientPhone  = (document.getElementById('client_phone')?.value || '').replace(/[\\s\\-().+]/g, '');
    const phoneOk = /^\\d{{9,}}$/.test(clientPhone);

    if (hasRoof    && !matRoof)       missing.push('Vyberte materiál střechy');
    if (hasRoof    && qRoof <= 0)     missing.push('Zadejte plochu střechy (m²)');
    if (hasCeil    && !matCeil)       missing.push('Vyberte materiál stropu');
    if (hasCeil    && qCeil <= 0)     missing.push('Zadejte plochu stropu (m²)');
    if (hasSikminy && !matSikminy)    missing.push('Vyberte materiál šikminy');
    if (hasSikminy && qSimkiny <= 0)  missing.push('Zadejte plochu šikminy (m²)');
    if (hasWin     && oknaCount === 0) missing.push('Přidejte alespoň jednu položku oken / dveří');
    if (!winOnly && !split)     missing.push('Vyberte způsob platby (záloha / doplatek)');
    if (!terminDays && !IS_DODATEK) missing.push('Vyberte termín dokončení');
    if (IS_DODATEK && !/^\\s*\\d{{1,2}}\\s*\\.\\s*\\d{{1,2}}\\s*\\.\\s*\\d{{4}}\\s*$/.test(document.getElementById('smlouva_datum').value))
      missing.push('Zadejte datum uzavření původní smlouvy (DD.MM.RRRR)');
    if (!terminZalohy2)         missing.push('Vyberte termín splatnosti zálohy');
    if (!phoneOk)               missing.push('Zadejte platné telefonní číslo (min. 9 číslic)');
    const clientEmail = (document.querySelector('input[name=client_email]')?.value || '').trim();
    if (!/^[^\\s@]+@[^\\s@]+\\.[^\\s@]+$/.test(clientEmail)) missing.push('Zadejte platný e-mail klienta');
    const clientDob = document.querySelector('input[name=client_dob]')?.value || '';
    if (!clientDob.trim())      missing.push('Zadejte datum narození klienta');
    else if (!dobValid(clientDob)) missing.push('Zadejte platné datum narození (DD.MM.RRRR)');
    if (eTotal <= 0 && missing.length === 0) missing.push('Vypočítejte cenu před odesláním');
  }}

  const box = document.getElementById('missing-list');
  if (missing.length > 0) {{
    box.innerHTML = '<strong>Před odesláním doplňte:</strong><ul>' +
      missing.map(function(m) {{ return '<li>' + m + '</li>'; }}).join('') + '</ul>';
    box.classList.remove('hidden');
  }} else {{
    box.classList.add('hidden');
    box.innerHTML = '';
  }}
  document.getElementById('submitBtn').disabled = missing.length > 0;
}}

// Number fields never take negative values (Typ práce, okna a dveře, Vlastní položky)
document.getElementById('mainForm').addEventListener('keydown', function(e) {{
  if (e.target.type === 'number' && (e.key === '-' || e.key === 'Subtract')) e.preventDefault();
}});
document.getElementById('mainForm').addEventListener('input', function(e) {{
  const el = e.target;
  if (el.type === 'number' && el.value !== '' && Number(el.value) < 0) el.value = String(Math.abs(Number(el.value)));
}}, true);
document.getElementById('mainForm').addEventListener('change', () => {{ calc(); checkSubmit(); updateStavebni(); updatePopisDila(); }});
// date of birth: mandatory, a real date DD.MM.RRRR (the server checks the same; 00.00.0000 used to crash the confirm)
function dobValid(v) {{
  v = (v || '').trim();
  const m = v.replace(/\\//g, '.').match(/^(\\d{{1,2}})\\s*\\.\\s*(\\d{{1,2}})\\s*\\.\\s*(\\d{{4}})$/);
  if (!m) return false;
  const d = new Date(+m[3], +m[2] - 1, +m[1]);
  return +m[3] >= 1900 && d.getFullYear() === +m[3] && d.getMonth() === +m[2] - 1 && d.getDate() === +m[1];
}}
document.getElementById('mainForm').addEventListener('submit', function(e) {{
  const dobEl = document.querySelector('input[name=client_dob]');
  if (dobEl && !dobValid(dobEl.value)) {{
    e.preventDefault(); e.stopImmediatePropagation();
    alert('Datum narození je povinné. Zadejte platné datum ve tvaru DD.MM.RRRR.');
    dobEl.focus();
    return;
  }}
  serializeForm();
}});
function serializeForm() {{
  oknaSerialize();
  const items = [];
  document.querySelectorAll('#custom-items-list .custom-item-row').forEach(function(row) {{
    const desc  = (row.querySelector('.ci-desc').value  || '').trim();
    const qty   = parseFloat(row.querySelector('.ci-qty').value)   || 0;
    const unit  = row.querySelector('.ci-unit').value;
    const price = parseFloat(row.querySelector('.ci-price').value) || 0;
    if (desc && qty > 0 && price > 0) items.push({{desc: desc, qty: qty, unit: unit, price: price}});
  }});
  document.getElementById('inp_custom_items').value = JSON.stringify(items);
  // '0', not '': FastAPI treats an empty form value as missing and would use the default '1' (with grant)
  document.getElementById('inp_grant_enabled_val').value = document.getElementById('grant_enabled').checked ? '1' : '0';
  document.getElementById('inp_remaining_grant_k_val').value = document.getElementById('remaining_grant_k').value || '';
  document.getElementById('inp_termin_dokonceni_manual').value = _manualFields.has('termin_dokonceni') ? '1' : '';
  document.getElementById('inp_popis_dila_manual').value = _manualFields.has('popis_dila') ? '1' : '';
  document.getElementById('inp_stavebni_pripravenost_manual').value = _manualFields.has('stavebni_pripravenost') ? '1' : '';
  const _td = document.querySelector('input[name="termin_days"]:checked');
  document.getElementById('inp_termin_days_val').value = _td ? _td.value : '';
  const _tc = document.querySelector('input[name="termin_cond"]:checked');
  document.getElementById('inp_termin_cond_val').value = _tc ? _tc.value : '';
}}

function prefillForm(d, templateMode) {{
  if (!d) return;
  function setVal(id, val) {{
    const el = document.getElementById(id);
    if (el && val !== '' && val !== undefined && val !== null) el.value = val;
  }}
  function radio(name, val) {{
    if (!val) return;
    document.querySelectorAll('input[name="' + name + '"]').forEach(function(inp) {{
      if (inp.value === val) inp.checked = true;
    }});
  }}
  function manualField(id, val) {{
    if (!val) return;
    _manualFields.add(id);
    const el = document.getElementById(id);
    if (!el) return;
    el.value = val;
    el.removeAttribute('readonly');
    const btn = document.getElementById('edit-btn-' + id);
    if (btn) {{ btn.classList.add('active'); btn.textContent = '\u21a9 Obnovit automatick\u00e9 vypl\u0148ov\u00e1n\u00ed'; }}
  }}
  if (d.has_roof)    document.getElementById('chk_roof').checked    = true;
  if (d.has_ceiling) document.getElementById('chk_ceiling').checked = true;
  if (d.has_sikminy) document.getElementById('chk_sikminy').checked = true;
  if (d.has_windows) document.getElementById('chk_windows').checked = true;
  onTypesChange();
  radio('material_roof',    d.material_roof);
  radio('material_ceiling', d.material_ceiling);
  radio('material_sikminy', d.material_sikminy);
  radio('split',            d.split);
  radio('termin_zalohy_2',  d.termin_zalohy_2);
  setVal('qty_m2_roof',       d.qty_m2_roof);
  setVal('qty_m2_ceiling',    d.qty_m2_ceiling);
  setVal('qty_m2_sikminy',    d.qty_m2_sikminy);
  setVal('qty_5100',          d.qty_5100);
  setVal('qty_5101',          d.qty_5101);
  setVal('thickness_roof',    d.thickness_roof);
  setVal('thickness_ceiling', d.thickness_ceiling);
  setVal('thickness_sikminy', d.thickness_sikminy);
  if (!templateMode) {{
    setVal('client_name',   d.client_name);
    setVal('client_street', d.client_street);
    setVal('client_zip',    d.client_zip);
    setVal('client_city',   d.client_city);
    setVal('client_email',  d.client_email);
    setVal('client_phone',  d.client_phone);
    setVal('client_dob',    d.client_dob);
    if (d.addr_same === false) {{
      const cb = document.getElementById('addr_same');
      if (cb) {{ cb.checked = false; document.getElementById('addr-custom').classList.remove('hidden'); }}
      setVal('adresa_realizace', d.adresa_realizace);
    }}
    if (d.kor_same === false) {{
      document.getElementById('kor_same').checked = false;
      document.getElementById('kor-custom').classList.remove('hidden');
      setVal('korespondencni_adresa', d.korespondencni_adresa);
    }}
  }}
  if (templateMode === 'nabidka') {{
    document.getElementById('grant_enabled').checked = d.grant_enabled !== false;
    document.getElementById('grant-choice').classList.add('hidden');
    updateGrantStatus();
  }} else if (!templateMode) {{
    // a template keeps the with/without-grant choice made when the form opened
    if (d.grant_enabled === false) document.getElementById('grant_enabled').checked = false;
    const grkEl = document.getElementById('remaining_grant_k');
    if (grkEl) grkEl.value = d.remaining_grant_k !== undefined ? d.remaining_grant_k : grkEl.value;
  }}
  oknaLoad(d.okna_items || '[]', d.okna_prace || '');
  ['extra_5000a','extra_5000b','extra_5000c'].forEach(function(n) {{
    if (d[n]) {{ const el = document.querySelector('input[name="' + n + '"]'); if (el) el.checked = true; }}
  }});
  if (d.custom_items && d.custom_items !== '[]') {{
    try {{
      JSON.parse(d.custom_items).forEach(function(item) {{
        addCustomItem();
        const rows = document.querySelectorAll('#custom-items-list .custom-item-row');
        const row = rows[rows.length - 1];
        if (row) {{
          row.querySelector('.ci-desc').value  = item.desc  || '';
          row.querySelector('.ci-qty').value   = item.qty   || '';
          row.querySelector('.ci-unit').value  = item.unit  || 'ks';
          row.querySelector('.ci-price').value = item.price || '';
        }}
      }});
    }} catch(e) {{}}
  }}
  calc();
  if (d.termin_dokonceni_manual && d.termin_dokonceni) manualField('termin_dokonceni', d.termin_dokonceni);
  else {{ radio('termin_days', d.termin_days); radio('termin_cond', d.termin_cond); updateTermin(); }}
  if (d.popis_dila_manual && d.popis_dila) manualField('popis_dila', d.popis_dila); else updatePopisDila();
  if (d.stavebni_pripravenost_manual && d.stavebni_pripravenost) manualField('stavebni_pripravenost', d.stavebni_pripravenost); else updateStavebni();
  [['popis_dila', d.popis_dila_stored], ['stavebni_pripravenost', d.stavebni_stored]].forEach(function(pair) {{
    const el = document.getElementById(pair[0]);
    if (el && pair[1] && pair[1].split(/\\s+/).join(' ').trim() !== el.value.split(/\\s+/).join(' ').trim()) manualField(pair[0], pair[1]);
  }});
  checkSubmit();
}}
oknaInit();
(function() {{
  const draft = {draft_json};
  prefillForm(draft);
  updateGrantStatus();
  // a new order asks first; a draft coming back from the preview and the dodatek already know
  if (!draft && !IS_DODATEK) openGrantChoice();
}})();

const _historyKey = '{key}';
function openHistoryOverlay() {{
  const ov = document.getElementById('history-overlay');
  ov.style.display = 'flex';
  const inp = document.getElementById('history-search-input');
  inp.value = '';
  historySearch();
  if (!IS_DODATEK) nabidkySearch();
  setTimeout(function() {{ inp.focus(); }}, 60);
}}
function closeHistoryOverlay() {{
  document.getElementById('history-overlay').style.display = 'none';
}}
let _historyTimer = null;
function historySearchDebounced() {{
  clearTimeout(_historyTimer);
  _historyTimer = setTimeout(historySearch, 300);
}}
function _escH(s) {{
  return String(s || '').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');
}}
function historySearch() {{
  const q = (document.getElementById('history-search-input').value || '').trim();
  const el = document.getElementById('history-results');
  el.innerHTML = '<p style="color:#aaa;font-size:13px;text-align:center;padding:20px 0;">Načítám…</p>';
  fetch('/order-form/history/search?key=' + encodeURIComponent(_historyKey) + '&q=' + encodeURIComponent(q))
    .then(function(r) {{ return r.json(); }})
    .then(function(data) {{
      if (!data.length) {{
        el.innerHTML = '<p style="color:#aaa;font-size:13px;text-align:center;padding:20px 0;">' +
          (q ? 'Žádné výsledky pro „' + _escH(q) + '“.' : 'Log je prázdný.') + '</p>';
        return;
      }}
      el.innerHTML = data.map(function(r) {{
        return '<div onclick="historyLoad(\\'' + _escH(r.log_id) + '\\')"' +
          ' style="padding:10px 12px;border-bottom:1px solid #f0f0f0;cursor:pointer;border-radius:4px;"' +
          ' onmouseover="this.style.background=\\'#fffbf0\\'" onmouseout="this.style.background=\\'\\'">' +
          '<div style="font-weight:bold;font-size:14px;">' + _escH(r.order_name) +
          ' <span style="font-weight:normal;color:#888;font-size:12px;">' + _escH((r.created_at || '').slice(0,10)) + '</span></div>' +
          '<div style="font-size:12px;color:#555;margin-top:2px;">' + _escH(r.partner_name) +
          (r.opportunity_name ? ' &middot; ' + _escH(r.opportunity_name) : '') + '</div>' +
          (r.salesperson ? '<div style="font-size:12px;color:#aaa;">' + _escH(r.salesperson) + '</div>' : '') +
          '</div>';
      }}).join('');
    }})
    .catch(function() {{
      el.innerHTML = '<p style="color:#c55;font-size:13px;text-align:center;padding:20px 0;">Chyba při načítání.</p>';
    }});
}}
function historyLoad(logId) {{
  fetch('/order-form/history/load/' + encodeURIComponent(logId) + '?key=' + encodeURIComponent(_historyKey))
    .then(function(r) {{
      if (!r.ok) throw new Error('not found');
      return r.json();
    }})
    .then(function(form) {{
      closeHistoryOverlay();
      resetFormForLoad();
      prefillForm(form, true);
    }})
    .catch(function() {{
      alert('Nepodařilo se načíst šablonu.');
    }});
}}
function resetFormForLoad() {{
  ['chk_roof','chk_ceiling','chk_sikminy','chk_windows'].forEach(function(id) {{
    const el = document.getElementById(id); if (el) el.checked = false;
  }});
  onTypesChange();
  document.getElementById('custom-items-list').innerHTML = '';
  ['extra_5000a','extra_5000b','extra_5000c'].forEach(function(n) {{
    const el = document.querySelector('input[name="' + n + '"]'); if (el) el.checked = false;
  }});
  Array.from(_manualFields).forEach(function(id) {{
    _manualFields.delete(id);
    const el = document.getElementById(id); if (el) el.readOnly = true;
    const btn = document.getElementById('edit-btn-' + id);
    if (btn) {{ btn.classList.remove('active'); btn.textContent = '\u270e Upravit'; }}
  }});
}}

// ── Nabídky: named variants saved on the opportunity, without creating an order ──
const _orderId = document.querySelector('#mainForm input[name=order_id]').value;
const _NAB_BTN = 'font-size:12px;padding:4px 10px;border:1px solid #ccc;border-radius:4px;background:#fff;cursor:pointer;';
function _nabUrl(path) {{ return '/order-form/nabidky' + path; }}
function _nabQs() {{ return 'order_id=' + encodeURIComponent(_orderId) + '&key=' + encodeURIComponent(_historyKey); }}
function _czDate(iso) {{ return (iso || '').split('-').reverse().join('.'); }}
function _nabJson(r) {{
  return r.json().catch(function() {{ return {{}}; }}).then(function(j) {{
    if (!r.ok) throw new Error(j.error || j.detail || ('HTTP ' + r.status));
    return j;
  }});
}}
function showNabidkaBanner(html, warn) {{
  const b = document.getElementById('nabidka-banner');
  b.innerHTML = html;
  b.style.background = warn ? '#fff4e5' : '#eef7ee';
  b.style.borderColor = warn ? '#f0c080' : '#c8e6c9';
  b.classList.remove('hidden');
}}
function saveNabidka() {{
  const anyType = ['chk_roof','chk_ceiling','chk_sikminy','chk_windows'].some(function(id) {{
    return document.getElementById(id).checked;
  }});
  if (!anyType) {{ alert('Nejdřív vyplňte alespoň jeden typ práce.'); return; }}
  const need = [];
  [['roof', 'chk_roof', 'materiál střechy', 'plochu střechy'], ['ceiling', 'chk_ceiling', 'materiál stropu', 'plochu stropu'],
   ['sikminy', 'chk_sikminy', 'materiál šikmin', 'plochu šikmin']].forEach(function(k) {{
    if (!document.getElementById(k[1]).checked) return;
    if (!document.querySelector('input[name=material_' + k[0] + ']:checked')) need.push(k[2]);
    if (!(parseFloat(document.getElementById('qty_m2_' + k[0]).value) > 0)) need.push(k[3]);
  }});
  if (document.getElementById('chk_windows').checked && !oknaItems.length) need.push('alespoň jednu položku oken / dveří');
  if (need.length) {{ alert('Před uložením nabídky doplňte: ' + need.join(', ') + '.'); return; }}
  const name = prompt('Název nabídky (např. „Varianta A – strop a okna“):', '');
  if (name === null) return;
  if (!name.trim()) {{ alert('Zadejte název nabídky.'); return; }}
  calc();
  serializeForm();
  const fd = new FormData(document.getElementById('mainForm'));
  fd.set('nabidka_name', name.trim());
  fd.set('js_total', String(window._lastTotal || ''));
  const btn = document.getElementById('nabidka-save-btn');
  btn.disabled = true;
  fetch(_nabUrl('/save'), {{method: 'POST', body: fd}})
    .then(_nabJson)
    .then(function(j) {{
      showNabidkaBanner('Nabídka <b>„' + _escH(j.name) + '“</b> uložena (celkem ' + fmt(j.total) + '). ' +
        'Najdete ji pod tlačítkem Načíst nabídku a v příležitosti na záložce Nabídky. Objednávka se nezměnila.', false);
    }})
    .catch(function(e) {{ alert('Nabídku se nepodařilo uložit: ' + e.message); }})
    .finally(function() {{ btn.disabled = false; }});
}}
function nabidkySearch() {{
  const el = document.getElementById('nabidky-results');
  el.innerHTML = '<p style="color:#aaa;font-size:13px;padding:6px 0;margin:0;">Načítám…</p>';
  fetch(_nabUrl('?' + _nabQs()))
    .then(_nabJson)
    .then(function(data) {{
      if (!data.length) {{
        el.innerHTML = '<p style="color:#aaa;font-size:13px;padding:6px 0;margin:0;">Zatím žádné uložené nabídky.</p>';
        return;
      }}
      el.innerHTML = data.map(function(r) {{
        const n = _escH(r.name);
        return '<div style="padding:8px 10px;border:1px solid #eee;border-radius:6px;margin-bottom:6px;">' +
          '<div style="display:flex;justify-content:space-between;gap:8px;align-items:baseline;">' +
            '<strong style="font-size:14px;">' + n + '</strong>' +
            '<span style="font-size:12px;color:#888;white-space:nowrap;">' + _escH(_czDate(r.created)) + '</span></div>' +
          '<div style="font-size:12px;color:#555;margin-top:2px;">' + (r.s_dotaci ? 'S dotací' : 'Bez dotace') +
            (r.polozky ? ' &middot; ' + _escH(r.polozky) : '') + '</div>' +
          '<div style="font-size:12px;color:#333;margin-top:2px;">Celkem ' + fmt(r.total) +
            (r.s_dotaci ? ' &middot; dotace ' + fmt(r.dotace) + ' &middot; konečná cena ' + fmt(r.konecna) : '') + '</div>' +
          '<div style="margin-top:6px;display:flex;gap:6px;flex-wrap:wrap;">' +
            '<button type="button" onclick="nabidkaLoad(' + Number(r.id) + ')" style="' + _NAB_BTN +
              'background:#c8a840;border-color:#c8a840;color:#fff;font-weight:bold;">Načíst</button>' +
            '<button type="button" data-name="' + n + '" onclick="nabidkaRename(' + Number(r.id) + ', this)" style="' + _NAB_BTN + '">Přejmenovat</button>' +
            '<button type="button" data-name="' + n + '" onclick="nabidkaDelete(' + Number(r.id) + ', this)" style="' + _NAB_BTN + 'color:#b33;">Smazat</button>' +
          '</div></div>';
      }}).join('');
    }})
    .catch(function() {{
      el.innerHTML = '<p style="color:#c55;font-size:13px;padding:6px 0;margin:0;">Chyba při načítání nabídek.</p>';
    }});
}}
function nabidkaLoad(id) {{
  fetch(_nabUrl('/' + id + '?' + _nabQs()))
    .then(_nabJson)
    .then(function(form) {{
      closeHistoryOverlay();
      resetFormForLoad();
      prefillForm(form, 'nabidka');
      const info = form._nabidka || {{}};
      const saved = Number(form.js_total || 0), now = window._lastTotal || 0;
      const warn = saved > 0 && Math.abs(saved - now) > 1;
      let html = 'Načtena nabídka <b>„' + _escH(info.name) + '“</b>' + (info.created ? ' z ' + _escH(_czDate(info.created)) : '') +
        '. Zkontrolujte údaje klienta a vytvořte objednávku.';
      if (warn) html += '<br><b>Pozor:</b> cena se od uložení nabídky změnila (při uložení ' + fmt(saved) + ', nyní ' + fmt(now) +
        '), pravděpodobně kvůli změně ceníku. Klientovi byla sdělena původní cena.';
      showNabidkaBanner(html, warn);
      window.scrollTo(0, 0);
    }})
    .catch(function(e) {{ alert('Nabídku se nepodařilo načíst: ' + e.message); }});
}}
function _nabPost(id, action, extra) {{
  const fd = new FormData();
  fd.set('order_id', _orderId);
  fd.set('key', _historyKey);
  Object.keys(extra || {{}}).forEach(function(k) {{ fd.set(k, extra[k]); }});
  return fetch(_nabUrl('/' + id + '/' + action), {{method: 'POST', body: fd}}).then(_nabJson);
}}
function nabidkaRename(id, btn) {{
  const name = prompt('Nový název nabídky:', btn.getAttribute('data-name') || '');
  if (name === null || !name.trim()) return;
  _nabPost(id, 'rename', {{name: name.trim()}}).then(nabidkySearch)
    .catch(function(e) {{ alert('Nabídku se nepodařilo přejmenovat: ' + e.message); }});
}}
function nabidkaDelete(id, btn) {{
  if (!confirm('Smazat nabídku „' + (btn.getAttribute('data-name') || '') + '“?')) return;
  _nabPost(id, 'delete').then(nabidkySearch)
    .catch(function(e) {{ alert('Nabídku se nepodařilo smazat: ' + e.message); }});
}}
document.addEventListener('DOMContentLoaded', function() {{
  document.getElementById('history-overlay').addEventListener('click', function(e) {{
    if (e.target === this) closeHistoryOverlay();
  }});
}});
</script>
<div id="history-overlay"
     style="display:none;position:fixed;inset:0;background:rgba(0,0,0,.45);z-index:9999;align-items:center;justify-content:center;">
  <div style="background:#fff;border-radius:10px;padding:24px;width:min(96vw,560px);max-height:80vh;
              display:flex;flex-direction:column;box-shadow:0 4px 24px rgba(0,0,0,.25);">
    <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:12px;">
      <strong style="font-size:16px;">{'Na&#269;&#237;st &#353;ablonu ze star&#353;&#237; zak&#225;zky' if dodatek else 'Načíst nabídku nebo šablonu'}</strong>
      <button type="button" onclick="closeHistoryOverlay()"
              style="font-size:22px;line-height:1;border:none;background:none;cursor:pointer;color:#888;padding:0 4px;">&times;</button>
    </div>
    <div{only_order} style="overflow-y:auto;max-height:36vh;margin-bottom:8px;">
      <div style="font-weight:bold;font-size:14px;margin-bottom:6px;">Uložené nabídky tohoto klienta</div>
      <div id="nabidky-results"></div>
    </div>
    <div{only_order} style="font-weight:bold;font-size:14px;margin:6px 0;">Šablona ze starší zakázky</div>
    <input type="text" id="history-search-input"
           placeholder="Hledat&#8230; zak&#225;zka, klient, p&#345;&#237;le&#382;itost, obchodn&#237;k"
           oninput="historySearchDebounced()" autocomplete="off"
           style="width:100%;padding:9px 12px;border:1px solid #ddd;border-radius:6px;font-size:14px;
                  margin-bottom:10px;box-sizing:border-box;">
    <div id="history-results" style="overflow-y:auto;flex:1;min-height:80px;max-height:50vh;"></div>
  </div>
</div>
</body>
</html>"""


@app.get('/order-form', response_class=HTMLResponse)
def order_form_get(order_id: int = Query(...), key: str = Query(...), test: int = Query(0), draft: str = Query(None)):
    if key != SERVICE_KEY:
        raise HTTPException(status_code=401, detail='Unauthorized')

    uid, models = odoo_connect()

    def call(model, method, args, kw={}):
        return models.execute_kw(ODOO_DB, uid, ODOO_API_KEY, model, method, args, kw)

    orders = call('sale.order', 'read', [[order_id]], {'fields': _DODATEK_ORDER_FIELDS + [
        'x_studio_adresa_realizace', 'x_studio_termin_dokonceni_2', 'x_objednavka_s_dotaci',
        'x_studio_popis_dila', 'x_studio_stavebni_pripravenost']})
    if not orders:
        raise HTTPException(status_code=404, detail=f'Objednávka {order_id} nenalezena')
    order = orders[0]

    partner_name = order['partner_id'][1] if order['partner_id'] else 'Neznámý zákazník'

    _p = call('res.partner', 'read', [[order['partner_id'][0]]], {'fields': ['name', 'email', 'phone', 'street', 'zip', 'city', 'x_studio_datum_narozeni']})[0] if order['partner_id'] else {}
    partner_email  = _p.get('email') or ''
    partner_phone  = _p.get('phone') or ''
    partner_street = _p.get('street') or ''
    partner_zip    = _p.get('zip') or ''
    partner_city   = _p.get('city') or ''
    _dob_raw       = _p.get('x_studio_datum_narozeni') or ''
    try:
        from datetime import date as _date
        _d = _date.fromisoformat(_dob_raw)
        partner_dob = f'{_d.day:02d}.{_d.month:02d}.{_d.year}'
    except Exception:
        partner_dob = ''

    zastavena_plocha = ''
    remaining_grant_k = '250000'
    if order.get('opportunity_id'):
        leads = call('crm.lead', 'read', [[order['opportunity_id'][0]]],
                     {'fields': ['name', 'x_studio_zastavena_plocha']})
        if leads:
            lead = leads[0]
            zastavena_plocha = lead.get('x_studio_zastavena_plocha') or ''
            m = re.search(r'->\$(\d+)', lead['name'])
            if m:
                remaining_grant_k = str(int(m.group(1)) * 1000)

    import json as _json
    _draft_form = _drafts.get(draft, {}).get('form') if draft else None
    if not _draft_form and order.get('order_line'):
        try:
            _draft_form = _order_form_prefill(call, order_id, order)
        except Exception:  # the form still works, just empty
            logging.error(f'Order form prefill failed for {order_id}:\n' + __import__('traceback').format_exc())
        _grant = int(order.get('x_studio_vyse_dotace_kc') or 0)
        if _draft_form and 'remaining_grant_k' not in _draft_form and _grant > int(remaining_grant_k or 0):
            remaining_grant_k = str(_grant)  # the opportunity's limit dropped since: don't recalculate the order lower
    if _draft_form:
        if _draft_form.get('client_name'):   partner_name   = _draft_form['client_name']
        if _draft_form.get('client_email'):  partner_email  = _draft_form['client_email']
        if _draft_form.get('client_phone'):  partner_phone  = _draft_form['client_phone']
        if _draft_form.get('client_street'): partner_street = _draft_form['client_street']
        if _draft_form.get('client_zip'):    partner_zip    = _draft_form['client_zip']
        if _draft_form.get('client_city'):   partner_city   = _draft_form['client_city']
        if _draft_form.get('client_dob'):    partner_dob    = _draft_form['client_dob']
        if 'remaining_grant_k' in _draft_form:
            remaining_grant_k = _draft_form['remaining_grant_k']
    draft_json = _json.dumps(_draft_form, ensure_ascii=True).replace('</', '<\\/') if _draft_form else 'null'

    return _form_page(dict(
        mode='order', order_id=order_id, order_name=order['name'], key=key, test=test,
        partner_name=partner_name, partner_street=partner_street, partner_zip=partner_zip,
        partner_city=partner_city, partner_email=partner_email, partner_phone=partner_phone,
        partner_dob=partner_dob, zastavena_plocha=zastavena_plocha,
        remaining_grant_k=remaining_grant_k, draft_json=draft_json))


@app.post('/order-form', response_class=HTMLResponse)
def order_form_post(
    order_id: int = Form(...),
    key: str = Form(...),
    test: int = Form(0),
    has_roof: str = Form(''),
    has_ceiling: str = Form(''),
    has_windows: str = Form(''),
    has_sikminy: str = Form(''),
    material_roof: str = Form(None),
    material_ceiling: str = Form(None),
    material_sikminy: str = Form(None),
    qty_m2_roof: str = Form(''),
    qty_m2_ceiling: str = Form(''),
    qty_m2_sikminy: str = Form(''),
    eligible_roof: float = Form(0),
    eligible_ceiling: float = Form(0),
    eligible_sikminy: float = Form(0),
    discount_pct_roof: float = Form(0),
    discount_pct_ceiling: float = Form(0),
    grant_amount: float = Form(0),
    split: str = Form(None),
    extra_5000a: str = Form(''),
    extra_5000b: str = Form(''),
    extra_5000c: str = Form(''),
    qty_5100: str = Form(''),
    qty_5101: str = Form(''),
    addr_same: str = Form(''),
    adresa_realizace: str = Form(''),
    kor_same: str = Form(''),
    korespondencni_adresa: str = Form(''),
    popis_dila: str = Form(''),
    thickness_roof: str = Form(''),
    thickness_ceiling: str = Form(''),
    thickness_sikminy: str = Form(''),
    termin_dokonceni: str = Form(''),
    termin_zalohy_2: str = Form(None),
    stavebni_pripravenost: str = Form(''),
    client_name: str = Form(''),
    client_street: str = Form(''),
    client_zip: str = Form(''),
    client_city: str = Form(''),
    client_email: str = Form(''),
    client_phone: str = Form(''),
    client_dob: str = Form(''),
    custom_items: str = Form('[]'),
    okna_items: str = Form('[]'),
    okna_prace: str = Form(''),
    grant_enabled_val: str = Form('1'),
    remaining_grant_k_val: str = Form(''),
    termin_days_val: str = Form(''),
    termin_cond_val: str = Form(''),
    termin_dokonceni_manual: str = Form(''),
    popis_dila_manual: str = Form(''),
    stavebni_pripravenost_manual: str = Form(''),
):
    if key != SERVICE_KEY:
        raise HTTPException(status_code=401, detail='Unauthorized')

    import traceback as _tb
    try:
        return _order_form_post_inner(
            order_id=order_id, key=key, test=test,
            has_roof=has_roof, has_ceiling=has_ceiling, has_windows=has_windows,
            has_sikminy=has_sikminy,
            material_roof=material_roof, material_ceiling=material_ceiling,
            material_sikminy=material_sikminy,
            qty_m2_roof=qty_m2_roof, qty_m2_ceiling=qty_m2_ceiling,
            qty_m2_sikminy=qty_m2_sikminy,
            eligible_roof=eligible_roof, eligible_ceiling=eligible_ceiling,
            eligible_sikminy=eligible_sikminy,
            discount_pct_roof=discount_pct_roof, discount_pct_ceiling=discount_pct_ceiling,
            grant_amount=grant_amount, split=split,
            extra_5000a=extra_5000a, extra_5000b=extra_5000b, extra_5000c=extra_5000c,
            qty_5100=qty_5100, qty_5101=qty_5101,
            addr_same=addr_same, adresa_realizace=adresa_realizace, popis_dila=popis_dila,
            thickness_roof=thickness_roof, thickness_ceiling=thickness_ceiling,
            thickness_sikminy=thickness_sikminy,
            termin_dokonceni=termin_dokonceni, termin_zalohy_2=termin_zalohy_2,
            stavebni_pripravenost=stavebni_pripravenost,
            client_name=client_name, client_street=client_street, client_zip=client_zip,
            client_city=client_city, client_email=client_email, client_phone=client_phone,
            client_dob=client_dob,
            custom_items=custom_items, okna_items=okna_items, okna_prace=okna_prace,
            grant_enabled_val=grant_enabled_val,
            remaining_grant_k_val=remaining_grant_k_val,
            termin_days_val=termin_days_val,
            termin_cond_val=termin_cond_val,
            termin_dokonceni_manual=termin_dokonceni_manual,
            popis_dila_manual=popis_dila_manual,
            stavebni_pripravenost_manual=stavebni_pripravenost_manual,
            kor_same=kor_same, korespondencni_adresa=korespondencni_adresa,
        )
    except HTTPException:
        raise
    except Exception:
        tb = _tb.format_exc()
        logging.error('order_form_post error:\n' + tb)
        import html as _html
        return HTMLResponse(status_code=500, content=f"""<!doctype html>
<html><head><meta charset="utf-8"><title>Chyba</title></head>
<body style="font-family:monospace;padding:24px;background:#fff8f8;">
<h2 style="color:#c00;">Chyba při zpracování objednávky</h2>
<pre style="background:#f5f5f5;padding:16px;border-radius:6px;overflow:auto;font-size:13px;">{_html.escape(tb)}</pre>
</body></html>""")


def _compute_order(call, f):
    """Order lines (sale.order.line create values) and payment totals for the submitted form.
    Shared by the order form (writes them to the order) and the dodatek form (keeps them local)."""
    client_name, custom_items, split, grant_amount = f['client_name'], f['custom_items'], f['split'], f['grant_amount']
    has_roof, has_ceiling, has_sikminy = f['has_roof'], f['has_ceiling'], f['has_sikminy']
    has_windows = f['has_windows']
    okna_items, okna_prace = f.get('okna_items') or '[]', f.get('okna_prace') or ''
    material_roof, material_ceiling, material_sikminy = f['material_roof'], f['material_ceiling'], f['material_sikminy']
    thickness_roof, thickness_ceiling, thickness_sikminy = f['thickness_roof'], f['thickness_ceiling'], f['thickness_sikminy']
    qty_m2_roof, qty_m2_ceiling, qty_m2_sikminy = f['qty_m2_roof'], f['qty_m2_ceiling'], f['qty_m2_sikminy']
    qty_5100, qty_5101 = f['qty_5100'], f['qty_5101']
    extra_5000a, extra_5000b, extra_5000c = f['extra_5000a'], f['extra_5000b'], f['extra_5000c']
    eligible_roof, eligible_ceiling, eligible_sikminy = f['eligible_roof'], f['eligible_ceiling'], f['eligible_sikminy']

    for label, value in (('plocha střechy', qty_m2_roof), ('plocha stropu', qty_m2_ceiling), ('plocha šikmin', qty_m2_sikminy),
                         ('pochozí plocha', qty_5100), ('revizní lávka', qty_5101), ('tloušťka izolace', thickness_roof),
                         ('tloušťka izolace', thickness_ceiling), ('tloušťka izolace', thickness_sikminy)):
        try:
            negative = float(value or 0) < 0
        except (TypeError, ValueError):
            negative = False
        if negative:
            raise HTTPException(status_code=400, detail=f'Záporná hodnota není dovolena: {label}.')

    TAX_RATE = 1.12
    LISTED = {'roof': 2002, 'ceiling': 751, 'windows': 8000}
    REF_MAP = {'thermofloc': '3000', 'supafil': '3100', 'strikana': '3200'}

    active_types = []
    if has_roof:    active_types.append('roof')
    if has_ceiling: active_types.append('ceiling')
    if has_sikminy: active_types.append('sikminy')
    if has_windows: active_types.append('windows')

    if not active_types:
        raise HTTPException(status_code=400, detail='Zadejte alespoň jeden typ práce')

    # Determine split percentages
    win_only = has_windows and not has_roof and not has_ceiling and not has_sikminy
    if win_only:
        split_pct = (80, 20)
    elif split:
        a, b = split.split('-')
        split_pct = (int(a), int(b))
    else:
        split_pct = (60, 40)

    doprava_prods = call('product.product', 'search_read',
                         [[['default_code', '=', 'D']]],
                         {'fields': ['id'], 'limit': 1})
    _first_name = (client_name or '').split()[0] if client_name else ''
    doprava_price = 100 + 21 * len(_first_name)

    order_lines = []

    COSMETIC_DISC = 3.0  # always show 3% discount; price_unit inflated to compensate

    def line_name_with_thickness(prod_name: str, t: str) -> str:
        if not t:
            return prod_name
        if re.search(r'\d+\s*cm', prod_name):
            return re.sub(r'\d+\s*cm', f'{t} cm', prod_name)
        return f'{prod_name} - tloušťka {t} cm'

    if has_roof and material_roof:
        ref = REF_MAP[material_roof] + 'A'
        qty = float(qty_m2_roof or 0)
        prods = call('product.product', 'search_read',
                     [[['default_code', '=', ref]]], {'fields': ['id', 'name'], 'limit': 1})
        if not prods:
            raise HTTPException(status_code=400, detail=f'Produkt [{ref}] nenalezen v Odoo')
        unit_price_incl = (eligible_roof / qty) / (1 - COSMETIC_DISC / 100) if qty else 0
        t_roof = (thickness_roof or '').strip()
        if not t_roof:
            rate = eligible_roof / qty if qty else 0
            t_roof = '30' if rate < 1500 else '35'
        order_lines.append((0, 0, {
            'product_id': prods[0]['id'],
            'name': line_name_with_thickness(prods[0].get('name', ''), t_roof),
            'product_uom_qty': qty,
            'price_unit': round(unit_price_incl / TAX_RATE, 2),
            'discount': COSMETIC_DISC,
        }))

    if has_ceiling and material_ceiling:
        ref = REF_MAP[material_ceiling] + 'B'
        qty = float(qty_m2_ceiling or 0)
        prods = call('product.product', 'search_read',
                     [[['default_code', '=', ref]]], {'fields': ['id', 'name'], 'limit': 1})
        if not prods:
            raise HTTPException(status_code=400, detail=f'Produkt [{ref}] nenalezen v Odoo')
        unit_price_incl = (eligible_ceiling / qty) / (1 - COSMETIC_DISC / 100) if qty else 0
        t_ceil = (thickness_ceiling or '').strip() or '25'
        order_lines.append((0, 0, {
            'product_id': prods[0]['id'],
            'name': line_name_with_thickness(prods[0].get('name', ''), t_ceil),
            'product_uom_qty': qty,
            'price_unit': round(unit_price_incl / TAX_RATE, 2),
            'discount': COSMETIC_DISC,
        }))

    if has_sikminy and material_sikminy:
        ref = REF_MAP[material_sikminy] + 'C'
        qty = float(qty_m2_sikminy or 0)
        prods = call('product.product', 'search_read',
                     [[['default_code', '=', ref]]], {'fields': ['id', 'name'], 'limit': 1})
        if not prods:
            raise HTTPException(status_code=400, detail=f'Produkt [{ref}] nenalezen v Odoo')
        unit_price_incl = (eligible_sikminy / qty) / (1 - COSMETIC_DISC / 100) if qty else 0
        t_sikminy = (thickness_sikminy or '').strip() or '35'
        order_lines.append((0, 0, {
            'product_id': prods[0]['id'],
            'name': line_name_with_thickness(prods[0].get('name', ''), t_sikminy),
            'product_uom_qty': qty,
            'price_unit': round(unit_price_incl / TAX_RATE, 2),
            'discount': COSMETIC_DISC,
        }))

    # Windows & doors: lines recomputed from the calculator items (prices from okna_cenik_2026.json, without VAT)
    okna_excl = 0
    if has_windows:
        import json as _jsonw
        try:
            okna_list = okna.normalize_items(_jsonw.loads(okna_items or '[]'))
            okna_work = _jsonw.loads(okna_prace) if okna_prace else None
            okna_rows = okna.lines(okna_list, okna_work)
            # combined with insulation: 5 000 / 10 000 Kč off by the insulation's price per m² incl. VAT
            ins_rates = [elig / float(q) for on, elig, q in (
                (has_roof, eligible_roof, qty_m2_roof), (has_ceiling, eligible_ceiling, qty_m2_ceiling),
                (has_sikminy, eligible_sikminy, qty_m2_sikminy)) if on and float(q or 0) > 0]
            okna_disc = okna.discount_for(okna_rows, okna.kombinace_sleva(ins_rates), TAX_RATE)
            okna_excl = okna.total_without_vat(okna_rows, okna_disc)
        except (okna.CenikError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=f'Okna a dveře: {exc}')
        if not okna_list:
            raise HTTPException(status_code=400, detail='Přidejte alespoň jednu položku oken / dveří.')
        codes = sorted({r['code'] for r in okna_rows})
        okna_prods = {p['default_code']: p['id'] for p in call(
            'product.product', 'search_read', [[['default_code', 'in', codes]]], {'fields': ['id', 'default_code']})}
        missing = [c for c in codes if c not in okna_prods]
        if missing:
            raise HTTPException(status_code=400, detail=f'Produkty {", ".join(missing)} nenalezeny v Odoo (setup_okna_products.py).')
        for r in okna_rows:
            order_lines.append((0, 0, {
                'product_id': okna_prods[r['code']],
                'name': r['name'],
                'product_uom_qty': r['qty'],
                'product_uom_id': OKNA_UOM_IDS[r['unit']],
                'price_unit': okna.unit_price(r['price']),
                'discount': okna_disc,
            }))

    if doprava_prods:
        order_lines.append((0, 0, {
            'product_id': doprava_prods[0]['id'],
            'product_uom_qty': 1,
            'price_unit': round(doprava_price / TAX_RATE, 2),
            'discount': 0,
        }))

    # Pochozí plocha / lávka (ceiling add-ons): 750 Kč/m² incl. VAT, lávka 1 m = 0.625 m². By the area of blown
    # insulation (roof + ceiling + šikminy, Thermofloc / Supafil) part of it is free: 4 m² at 50 m² rising
    # linearly to 12 m² at 100 m² and more (pochozí plocha first, then lávka).
    qty_5100_f = float(qty_5100 or 0) if has_ceiling else 0.0
    qty_5101_f = float(qty_5101 or 0) if has_ceiling else 0.0
    pochozi_eff_m2 = qty_5100_f + qty_5101_f * POCHOZI_LAVKA_M2
    blown_m2 = sum(float(q or 0) for on, mat, q in (
        (has_roof, material_roof, qty_m2_roof), (has_ceiling, material_ceiling, qty_m2_ceiling),
        (has_sikminy, material_sikminy, qty_m2_sikminy)) if on and mat in BLOWN_MATERIALS)
    free_m2 = min(pochozi_free_m2(blown_m2), pochozi_eff_m2)
    free_5100 = min(free_m2, qty_5100_f)
    free_5101 = round((free_m2 - free_5100) / POCHOZI_LAVKA_M2, 2)
    # priced by the line quantities (free lávka rounded to 0.01 m), same as the form
    pochozi_total_incl = round(((qty_5100_f - free_5100) + (qty_5101_f - free_5101) * POCHOZI_LAVKA_M2) * POCHOZI_M2_INCL)

    # Extra add-on products (no grant/discount involvement)
    extra_needed = []
    if has_roof and extra_5000a: extra_needed.append('5000A')
    if has_roof and extra_5000b: extra_needed.append('5000B')
    if has_roof and extra_5000c: extra_needed.append('5000C')
    if has_ceiling and qty_5100_f > 0: extra_needed.append('5100')
    if has_ceiling and qty_5101_f > 0: extra_needed.append('5101')
    if extra_needed:
        extra_prods = call('product.product', 'search_read',
                           [[['default_code', 'in', extra_needed]]],
                           {'fields': ['id', 'default_code', 'lst_price', 'display_name'], 'limit': 10})
        extra_map = {p['default_code']: p for p in extra_prods}
        for code in ['5000A', '5000B', '5000C']:
            if code in extra_map:
                order_lines.append((0, 0, {
                    'product_id': extra_map[code]['id'],
                    'product_uom_qty': 1,
                    'price_unit': extra_map[code].get('lst_price', 0),
                    'discount': 0,
                }))
        for code, qty_f, free_f, conv in [('5100', qty_5100_f, free_5100, 1.0),
                                          ('5101', qty_5101_f, free_5101, POCHOZI_LAVKA_M2)]:
            if code not in extra_map or qty_f <= 0:
                continue
            price_unit = round(POCHOZI_M2_INCL * conv / TAX_RATE, 2)
            if free_f > 0:  # the free part: its own line at 100 % discount
                order_lines.append((0, 0, {
                    'product_id': extra_map[code]['id'],
                    'name': f"{extra_map[code]['display_name']} – zdarma (k zateplení foukanou izolací)",
                    'product_uom_qty': free_f,
                    'price_unit': price_unit,
                    'discount': 100,
                }))
            if qty_f - free_f > 0:
                order_lines.append((0, 0, {
                    'product_id': extra_map[code]['id'],
                    'product_uom_qty': round(qty_f - free_f, 2),
                    'price_unit': price_unit,
                    'discount': 0,
                }))

    import json as _json
    custom_items_list = []
    try:
        custom_items_list = _json.loads(custom_items) if custom_items else []
    except Exception:
        pass
    UOM_MAP = {'ks': 1, 'm': 9, 'm2': 11}
    if custom_items_list:
        custom_prod = call('product.product', 'search_read',
                           [[['default_code', '=', 'XXX']]], {'fields': ['id'], 'limit': 1})
        if not custom_prod:
            raise HTTPException(status_code=400, detail='Produkt [XXX] nenalezen v Odoo. Spus\u0165te setup_custom_product.py.')
        custom_prod_id = custom_prod[0]['id']
        for item in custom_items_list:
            item_qty   = float(item.get('qty')   or 0)
            item_price = float(item.get('price') or 0)
            item_uom   = UOM_MAP.get(item.get('unit', 'ks'), 1)
            if item_qty > 0 and item_price > 0:
                order_lines.append((0, 0, {
                    'product_id':      custom_prod_id,
                    'name':            item.get('desc') or 'Vlastn\u00ed polo\u017eka',
                    'product_uom_qty': item_qty,
                    'product_uom_id':  item_uom,
                    'price_unit':      item_price,
                    'discount':        0,
                }))
    custom_total_incl = round(sum(
        float(item.get('qty') or 0) * float(item.get('price') or 0) * TAX_RATE
        for item in custom_items_list
        if float(item.get('qty') or 0) > 0 and float(item.get('price') or 0) > 0
    ))
    okna_incl = round(okna_excl * TAX_RATE)
    total = eligible_roof + eligible_ceiling + eligible_sikminy + okna_incl + doprava_price + pochozi_total_incl + custom_total_incl
    # Split and final price from the order total exactly as Odoo will compute it and the contract prints it
    # (whole Kč), so Celkem = záloha + doplatek = dotace + konečná cena; the sum above can be 1 Kč off.
    if order_lines:
        try:
            total = int('{:.0f}'.format(_dodatek_lines(call, [cmd[2] for cmd in order_lines])[1]['amount_total']))
        except RuntimeError:  # a tax the helper can't compute: keep the form's sum
            logging.warning('Odoo-exact total not available, split from the form sum')
    total_for_split = total
    zaloha   = round(total_for_split * split_pct[0] / 100)
    doplatek = total_for_split - zaloha
    client_pays = round(total_for_split - grant_amount)
    insul_area = ((float(qty_m2_roof or 0) if has_roof else 0) + (float(qty_m2_ceiling or 0) if has_ceiling else 0)
                  + (float(qty_m2_sikminy or 0) if has_sikminy else 0))
    return {
        'lines': [cmd[2] for cmd in order_lines], 'zaloha': zaloha, 'doplatek': doplatek,
        'client_pays': client_pays, 'grant_amount': grant_amount, 'insul_area': insul_area,
        'split_pct': split_pct,
    }


def _order_form_post_inner(
    order_id, key, test,
    has_roof, has_ceiling, has_windows, has_sikminy,
    material_roof, material_ceiling, material_sikminy,
    qty_m2_roof, qty_m2_ceiling, qty_m2_sikminy,
    eligible_roof, eligible_ceiling,
    eligible_sikminy,
    discount_pct_roof, discount_pct_ceiling,
    grant_amount, split,
    extra_5000a, extra_5000b, extra_5000c,
    qty_5100, qty_5101,
    addr_same, adresa_realizace, popis_dila,
    thickness_roof, thickness_ceiling, thickness_sikminy,
    termin_dokonceni, termin_zalohy_2,
    stavebni_pripravenost,
    client_name, client_street, client_zip,
    client_city, client_email, client_phone,
    client_dob,
    custom_items='[]',
    okna_items='[]',
    okna_prace='',
    grant_enabled_val='1',
    remaining_grant_k_val='',
    termin_days_val='',
    termin_cond_val='',
    termin_dokonceni_manual='',
    popis_dila_manual='',
    stavebni_pripravenost_manual='',
    kor_same='1',
    korespondencni_adresa='',
):
    client_dob_iso = _dob_iso(client_dob)  # before anything is written to the order

    uid, models = odoo_connect()

    def call(model, method, args, kw={}):
        return models.execute_kw(ODOO_DB, uid, ODOO_API_KEY, model, method, args, kw)

    _c = _compute_order(call, dict(locals()))
    order_lines = [(5, 0, 0)] + [(0, 0, vals) for vals in _c['lines']]
    zaloha, doplatek, client_pays = _c['zaloha'], _c['doplatek'], _c['client_pays']
    insul_area = _c['insul_area']

    addr_value = 'shodné s trvalou adresou' if addr_same else (adresa_realizace or '')

    # If the order was already confirmed (state='sale'), reset it to draft first so we can
    # replace its lines; confirmed orders reject the (5,0,0) line-deletion command.
    current_state = call('sale.order', 'read', [[order_id]], {'fields': ['state']})[0]['state']
    if current_state == 'sale':
        call('sale.order', 'action_cancel', [[order_id]])
        call('sale.order', 'action_draft', [[order_id]])

    call('sale.order', 'write', [[order_id], {
        'order_line': order_lines,
        'x_studio_zaloha_kc': zaloha,
        'x_studio_doplatek_kc': doplatek,
        'x_studio_vyse_dotace_kc': round(grant_amount),
        'x_studio_cena_po_odecteni_dotace': max(0, client_pays),
        'x_studio_float_field_45q_1jsh2tmcd': insul_area,
        'x_studio_adresa_realizace': addr_value,
        'x_korespondencni_adresa': kor_adresa_value(kor_same, korespondencni_adresa),
        'x_objednavka_s_dotaci': 's_dotaci' if grant_enabled_val not in ('', '0', 'false', 'False') else 'bez_dotace',
        'x_studio_popis_dila': popis_dila or '',
        'x_studio_termin_dokonceni_2': termin_dokonceni or '',
        'x_studio_termin_zalohy_2': termin_zalohy_2 or '',
        'x_studio_stavebni_pripravenost': stavebni_pripravenost or '',
        'x_studio_datum_podpisu_smlouvy': date.today().isoformat(),
    }])

    # Generate contract PDF immediately after saving
    updated = call('sale.order', 'read', [[order_id]], {'fields': [
        'name', 'partner_id', 'amount_total', 'amount_untaxed', 'amount_tax', 'order_line',
        'x_studio_adresa_realizace', 'x_korespondencni_adresa', 'x_studio_popis_dila', 'user_id', 'opportunity_id',
        'x_studio_zaloha_kc', 'x_studio_termin_zalohy_2',
        'x_studio_doplatek_kc', 'x_studio_termin_dokonceni_2',
        'x_studio_stavebni_pripravenost', 'x_studio_datum_podpisu_smlouvy',
        'x_studio_float_field_45q_1jsh2tmcd', 'x_studio_vyse_dotace_kc',
        'x_studio_cena_po_odecteni_dotace',
    ]})[0]

    # Look up CRM lead fields for sign request annotation
    _crm_opportunity = ''
    _crm_tipar = ''
    _crm_obchodnik = ''
    _tipar_partner_id = None
    if updated.get('opportunity_id'):
        _lead = call('crm.lead', 'read', [[updated['opportunity_id'][0]]],
                     {'fields': ['name', 'user_id', 'x_studio_tipar_3']})
        if _lead:
            _lead = _lead[0]
            _crm_opportunity = _lead.get('name') or ''
            _crm_obchodnik   = (_lead.get('user_id') or [None, ''])[1] or ''
            _crm_tipar       = (_lead.get('x_studio_tipar_3') or [None, ''])[1] or ''
            _tipar_uid = (_lead.get('x_studio_tipar_3') or [None])[0]
            if _tipar_uid:
                _tu = call('res.users', 'read', [[_tipar_uid]], {'fields': ['partner_id']})
                if _tu:
                    _tipar_partner_id = _tu[0]['partner_id'][0]
    partner_id_val = updated['partner_id'][0]
    partner = call('res.partner', 'read', [[partner_id_val]], {'fields': [
        'name', 'street', 'zip', 'city', 'email', 'phone', 'x_studio_datum_narozeni',
    ]})[0]
    patch = {}
    if client_name:
        partner['name'] = client_name
    if client_street:
        partner['street'] = client_street
    if client_zip:
        partner['zip'] = client_zip
    if client_city:
        partner['city'] = client_city
    if client_email:
        patch['email'] = client_email
    if client_phone and client_phone.strip() != (partner.get('phone') or '').strip():
        patch['phone'] = client_phone.strip()  # the form wins (also over a phone already in Odoo)
    if client_dob_iso != partner.get('x_studio_datum_narozeni'):
        patch['x_studio_datum_narozeni'] = client_dob_iso  # the form wins (also over a date already in Odoo)
    partner.update(patch)  # apply locally for PDF; Odoo write deferred to confirm
    if not partner.get('email') or '@' not in partner['email']:
        raise HTTPException(status_code=400, detail='E-mail klienta je povinný pro odeslání smlouvy k podpisu.')
    lines = call('sale.order.line', 'read', [updated['order_line']], {'fields': [
        'product_id', 'name', 'product_uom_qty', 'product_uom_id',
        'price_unit', 'price_subtotal', 'discount', 'display_type', 'is_downpayment',
    ]})
    pdf_bytes = generate_contract(updated, partner, lines)
    _client_name = partner.get('name', '')
    _doc_prefix = f'{_client_name} - {updated["name"]}' if _client_name else updated['name']
    filename = f"Smlouva_{_doc_prefix}.pdf"

    salesperson_partner_id = None
    if updated.get('user_id'):
        sp_user = call('res.users', 'read', [[updated['user_id'][0]]], {'fields': ['partner_id']})
        if sp_user:
            salesperson_partner_id = sp_user[0]['partner_id'][0]

    import uuid as _uuid, json as _json, time as _time
    _cutoff = _time.time() - 7200
    for _k in [k for k, v in list(_drafts.items()) if v.get('created', 0) < _cutoff]:
        _drafts.pop(_k, None)
    token = _uuid.uuid4().hex
    _drafts[token] = {
        'created': _time.time(), 'order_id': order_id,
        'partner_id_val': partner_id_val, 'partner': partner, 'patch': patch,
        'pdf_bytes': pdf_bytes, 'filename': filename,
        '_crm_opportunity': _crm_opportunity, '_crm_tipar': _crm_tipar,
        '_crm_obchodnik': _crm_obchodnik, '_tipar_partner_id': _tipar_partner_id,
        'salesperson_partner_id': salesperson_partner_id,
        'order_name': updated['name'], 'test': test,
        'form': {
            'has_roof': bool(has_roof), 'has_ceiling': bool(has_ceiling),
            'has_sikminy': bool(has_sikminy), 'has_windows': bool(has_windows),
            'extra_5000a': bool(extra_5000a),
            'extra_5000b': bool(extra_5000b), 'extra_5000c': bool(extra_5000c),
            'material_roof': material_roof or '', 'material_ceiling': material_ceiling or '',
            'material_sikminy': material_sikminy or '', 'split': split or '',
            'qty_m2_roof': qty_m2_roof or '', 'qty_m2_ceiling': qty_m2_ceiling or '',
            'qty_m2_sikminy': qty_m2_sikminy or '', 'qty_5100': qty_5100 or '',
            'qty_5101': qty_5101 or '', 'thickness_roof': thickness_roof or '',
            'thickness_ceiling': thickness_ceiling or '', 'thickness_sikminy': thickness_sikminy or '',
            'termin_dokonceni': termin_dokonceni or '', 'termin_zalohy_2': termin_zalohy_2 or '',
            'termin_days': termin_days_val or '', 'termin_cond': termin_cond_val or '',
            'grant_enabled': grant_enabled_val not in ('', '0', 'false', 'False'),
            'remaining_grant_k': remaining_grant_k_val or '',
            'addr_same': bool(addr_same), 'adresa_realizace': adresa_realizace or '',
            'kor_same': bool(kor_same), 'korespondencni_adresa': korespondencni_adresa or '',
            'popis_dila': popis_dila or '', 'stavebni_pripravenost': stavebni_pripravenost or '',
            'termin_dokonceni_manual': bool(termin_dokonceni_manual),
            'popis_dila_manual': bool(popis_dila_manual),
            'stavebni_pripravenost_manual': bool(stavebni_pripravenost_manual),
            'client_name': client_name or '', 'client_street': client_street or '',
            'client_zip': client_zip or '', 'client_city': client_city or '',
            'client_email': client_email or '', 'client_phone': client_phone or '',
            'client_dob': client_dob or '', 'custom_items': custom_items or '[]',
            'okna_items': okna_items or '[]', 'okna_prace': okna_prace or '',
        },
    }

    import uuid as _uuid3, datetime as _dt3
    _append_log_entry({
        'log_id':           _uuid3.uuid4().hex,
        'kind':             'preview',  # not offered as a template, only reopens this order's form
        'order_id':         order_id,
        'order_name':       updated['name'],
        'partner_name':     partner.get('name', ''),
        'opportunity_name': _crm_opportunity,
        'salesperson':      _crm_obchodnik,
        'created_at':       _dt3.datetime.now().isoformat(timespec='seconds'),
        'form':             _drafts[token]['form'],
    })

    _pdf_url   = f'/order-form/preview-pdf/{token}?key={key}'
    # Pages as images: iOS Safari shows only the first page of a PDF in an iframe
    from pypdf import PdfReader as _PdfReader
    _pages_html = ''.join(
        f'<img src="/order-form/preview-page/{token}/{i}?key={key}" alt="Strana {i + 1}" loading="lazy">'
        for i in range(len(_PdfReader(io.BytesIO(pdf_bytes)).pages)))
    _back_url  = f'/order-form?order_id={order_id}&key={key}&draft={token}'
    _p_display = partner.get('name', '')
    _o_name    = updated['name']
    _t_banner  = ('<div style="background:#c00;color:#fff;font-size:12px;font-weight:bold;'
                  'text-align:center;padding:4px 8px;border-radius:4px;margin-bottom:12px;">'
                  'TEST REŽIM</div>') if test else ''

    return f"""<!doctype html>
<html><head><meta charset="utf-8"><title>Náhled smlouvy &mdash; {_o_name}</title>
<style>
*,*::before,*::after{{box-sizing:border-box}}
body{{font-family:Arial,sans-serif;background:#f5f5f5;color:#333;margin:0;padding:20px}}
.card{{background:#fff;border-radius:8px;padding:24px;max-width:880px;margin:auto;box-shadow:0 2px 8px rgba(0,0,0,.12)}}
h2{{margin:0 0 4px;font-size:20px}}
.sub{{color:#888;font-size:13px;margin-bottom:8px}}
.info{{font-size:13px;color:#555;margin:0 0 16px;padding:10px 14px;background:#fffbf0;border:1px solid #f0e0a0;border-radius:6px}}
.pages img{{width:100%;border:1px solid #ddd;border-radius:4px;display:block;margin-top:12px;background:#fff}}
.pdf-link{{display:inline-block;font-size:13px;color:#8a6d1a}}
.actions{{display:flex;gap:12px;margin-top:20px;flex-wrap:wrap;align-items:center}}
.btn-back{{padding:12px 24px;font-size:15px;border:2px solid #999;border-radius:6px;background:#fff;color:#555;cursor:pointer;text-decoration:none;font-weight:500}}
.btn-back:hover{{background:#f5f5f5}}
.btn-ok{{padding:12px 28px;font-size:15px;background:#c8a840;color:#fff;border:none;border-radius:6px;cursor:pointer;font-weight:bold}}
.btn-ok:hover{{background:#b5942e}}
</style></head>
<body><div class="card">
  {_t_banner}
  <h2>Náhled smlouvy</h2>
  <div class="sub">{_p_display} &middot; {_o_name}</div>
  <div class="info">Zkontrolujte vygenerovanou smlouvu. Pokud je vše v pořádku, klikněte na
    <strong>Potvrdit a odeslat k podpisu</strong> &mdash; teprve poté bude smlouva odeslána klientovi.</div>
  <a class="pdf-link" href="{_pdf_url}" target="_blank">Otevřít PDF</a>
  <div class="pages">{_pages_html}</div>
  <div class="actions">
    <a href="{_back_url}" class="btn-back">&#8592; Zpět na formulář</a>
    <form method="post" action="/order-form/confirm" style="margin:0">
      <input type="hidden" name="key" value="{key}">
      <input type="hidden" name="token" value="{token}">
      <button type="submit" class="btn-ok">&#10003; Potvrdit a odeslat k podpisu</button>
    </form>
  </div>
</div></body></html>"""

def _order_form_confirm_inner(token, draft):
    uid, models = odoo_connect()

    def call(model, method, args, kw={}):
        return models.execute_kw(ODOO_DB, uid, ODOO_API_KEY, model, method, args, kw)

    order_id               = draft['order_id']
    partner_id_val         = draft['partner_id_val']
    partner                = draft['partner']
    patch                  = draft['patch']
    pdf_bytes              = draft['pdf_bytes']
    filename               = draft['filename']
    test                   = draft['test']
    order_name             = draft['order_name']
    _crm_opportunity       = draft['_crm_opportunity']
    _crm_tipar             = draft['_crm_tipar']
    _crm_obchodnik         = draft['_crm_obchodnik']
    _tipar_partner_id      = draft['_tipar_partner_id']
    salesperson_partner_id = draft['salesperson_partner_id']

    if patch:
        _write_client_patch(call, partner_id_val, patch, f'objednávkového formuláře ({order_name})', order_id)

    call('ir.attachment', 'create', [{
        'name': filename,
        'res_model': 'sale.order',
        'res_id': order_id,
        'type': 'binary',
        'datas': base64.b64encode(pdf_bytes).decode(),
        'mimetype': 'application/pdf',
    }])

    sign_url = None
    sign_note = ''
    try:
        _req_id, sign_url = _create_sign_request(
            call, pdf_bytes, order_name,
            partner_id_val, partner.get('email', ''),
            company_partner_id=_SIGN_TEST_PARTNER_ID if test else _SIGN_COMPANY_PARTNER_ID,
            company_email=_SIGN_TEST_EMAIL if test else _SIGN_COMPANY_EMAIL,
            salesperson_partner_id=salesperson_partner_id,
            client_name=partner.get('name', ''),
            crm_opportunity=_crm_opportunity,
            crm_tipar=_crm_tipar,
            crm_obchodnik=_crm_obchodnik,
            tipar_partner_id=_tipar_partner_id,
        )
        call('sale.order', 'write', [[order_id], {'state': 'sent'}])
        call('sale.order', 'message_post', [[order_id]], {
            'body': (
                'Smlouva odeslána k podpisu. '
                f'Čeká na podpis: {partner.get("name", "")} (Objednatel), '
                'Lukáš Najman, LUNASTAV CZ s.r.o. (Zhotovitel).'
            ),
            'message_type': 'comment',
            'subtype_xmlid': 'mail.mt_note',
        })
    except Exception as exc:
        import html as _html
        sign_note = (f'<p style="color:#c55;font-size:13px;margin:8px 0 0;">'
                     f'Chyba při odesílání k podpisu: {_html.escape(str(exc))}</p>')

    _drafts.pop(token, None)

    import uuid as _uuid2, datetime as _dt2
    try:
        _append_log_entry({
            'log_id':           _uuid2.uuid4().hex,
            'order_id':         order_id,
            'order_name':       order_name,
            'partner_name':     partner.get('name', ''),
            'opportunity_name': draft.get('_crm_opportunity', ''),
            'salesperson':      draft.get('_crm_obchodnik', ''),
            'created_at':       _dt2.datetime.now().isoformat(timespec='seconds'),
            'form':             draft.get('form', {}),
        })
    except Exception as _le:
        logging.error(f'Log append failed: {_le}')

    odoo_order_url = f'{ODOO_URL}/odoo/sales/{order_id}'
    sign_block = ''
    if sign_url:
        qr_html = ''
        try:
            import segno as _segno
            buf = io.BytesIO()
            _segno.make(sign_url, error='H').save(buf, kind='svg', scale=6, border=2)
            qr_svg = buf.getvalue().decode('utf-8')
            qr_html = (f'<p style="margin-top:28px;color:#888;font-size:13px;">'
                       f'nebo naskenujte QR kód telefonem:</p>'
                       f'<div style="display:inline-block;padding:12px;background:#fff;'
                       f'border:1px solid #e0e0e0;border-radius:8px;margin-top:4px;">'
                       f'{qr_svg}</div>')
        except Exception:
            pass
        sign_block = (f'<a href="{sign_url}" target="_blank" style="display:inline-block;'
                      f'margin-top:20px;padding:19px 42px;background:#c8a840;color:#fff;'
                      f'text-decoration:none;border-radius:6px;font-size:22px;font-weight:bold;letter-spacing:1px;">'
                      f'ZOBRAZIT DOKUMENT</a>{qr_html}')

    return f"""<!doctype html>
<html><head><meta charset="utf-8"><title>Objednávka vytvořena</title></head>
<body style="font-family:Arial,sans-serif;text-align:center;padding:60px;color:#333;background:#f9f9f9;">
  <div style="background:#fff;border-radius:8px;padding:40px;max-width:520px;margin:auto;box-shadow:0 2px 8px rgba(0,0,0,.1);">
    <div style="font-size:56px;margin-bottom:12px;">&#10003;</div>
    <h2 style="margin:0 0 8px;">Objednávka vytvořena</h2>
    <p style="color:#555;font-size:14px;margin:0;">{order_name}</p>
    {sign_note}
    {sign_block}
    <p style="margin-top:24px;"><a href="{odoo_order_url}" style="color:#aaa;font-size:13px;">Zpět do Odoo</a></p>
  </div>
</body></html>"""


@app.post('/order-form/confirm', response_class=HTMLResponse)
def order_form_confirm(token: str = Form(...), key: str = Form(...)):
    if key != SERVICE_KEY:
        raise HTTPException(status_code=401, detail='Unauthorized')
    draft = _drafts.get(token)
    if not draft:
        raise HTTPException(status_code=400,
            detail='Relace vypršela nebo nebyla nalezena. Vraťte se na formulář a odešlete znovu.')
    import traceback as _tb
    try:
        return _order_form_confirm_inner(token, draft)
    except HTTPException:
        raise
    except Exception:
        tb = _tb.format_exc()
        logging.error('order_form_confirm error:\n' + tb)
        import html as _html
        return HTMLResponse(status_code=500, content=f"""<!doctype html>
<html><head><meta charset="utf-8"><title>Chyba</title></head>
<body style="font-family:monospace;padding:24px;background:#fff8f8;">
<h2 style="color:#c00;">Chyba při potvrzování objednávky</h2>
<pre style="background:#f5f5f5;padding:16px;border-radius:6px;overflow:auto;font-size:13px;">{_html.escape(tb)}</pre>
</body></html>""")


@app.get('/order-form/preview-page/{token}/{page}')
def order_form_preview_page(token: str, page: int, key: str = Query(...)):
    if key != SERVICE_KEY:
        raise HTTPException(status_code=403, detail='Forbidden')
    draft = _drafts.get(token)
    if not draft:
        raise HTTPException(status_code=404, detail='Preview not found or expired')
    from fastapi.responses import Response
    return Response(_render_preview_page(draft, page), media_type='image/png',
                    headers={'Cache-Control': 'private, max-age=7200'})


_pdfium_lock = _threading.Lock()


def _render_preview_page(draft, page):
    # pdfium is not thread-safe and the browser requests all pages at once; parallel renders
    # crash the process and lose every in-memory draft. One at a time, cached per draft.
    cache = draft.setdefault('page_png', {})
    if page in cache:
        return cache[page]
    import pypdfium2
    with _pdfium_lock:
        if page in cache:
            return cache[page]
        pdf = pypdfium2.PdfDocument(draft['pdf_bytes'])
        try:
            if not 0 <= page < len(pdf):
                raise HTTPException(status_code=404, detail='Page not found')
            buf = io.BytesIO()
            pg = pdf[page]
            pg.render(scale=1.6).to_pil().save(buf, format='PNG', optimize=True)
            pg.close()
        finally:
            pdf.close()
        cache[page] = buf.getvalue()
    return cache[page]


@app.get('/order-form/preview-pdf/{token}')
def order_form_preview_pdf(token: str, key: str = Query(...)):
    if key != SERVICE_KEY:
        raise HTTPException(status_code=403, detail='Forbidden')
    draft = _drafts.get(token)
    if not draft:
        raise HTTPException(status_code=404, detail='Preview not found or expired')
    return StreamingResponse(
        io.BytesIO(draft['pdf_bytes']),
        media_type='application/pdf',
        headers={'Content-Disposition': 'inline; filename="preview.pdf"'},
    )


@app.get('/order-form/history/search')
def history_search(key: str = Query(...), q: str = Query('')):
    if key != SERVICE_KEY:
        raise HTTPException(status_code=403, detail='Forbidden')
    import json as _json2
    from fastapi.responses import JSONResponse
    q_lower = q.lower().strip()
    results = []
    try:
        with open(_LOG_FILE, 'r', encoding='utf-8') as _lf:
            lines = _lf.readlines()
    except FileNotFoundError:
        lines = []
    for raw in reversed(lines):
        raw = raw.strip()
        if not raw:
            continue
        try:
            entry = _json2.loads(raw)
        except Exception:
            continue
        if entry.get('kind') == 'preview':
            continue
        if q_lower and not any(
            q_lower in str(entry.get(k, '')).lower()
            for k in ('order_name', 'partner_name', 'opportunity_name', 'salesperson', 'created_at')
        ):
            continue
        results.append({
            'log_id':           entry.get('log_id', ''),
            'order_name':       entry.get('order_name', ''),
            'partner_name':     entry.get('partner_name', ''),
            'opportunity_name': entry.get('opportunity_name', ''),
            'salesperson':      entry.get('salesperson', ''),
            'created_at':       entry.get('created_at', ''),
        })
        if len(results) >= 30:
            break
    return JSONResponse(results)


@app.get('/order-form/history/load/{log_id}')
def history_load(log_id: str, key: str = Query(...)):
    if key != SERVICE_KEY:
        raise HTTPException(status_code=403, detail='Forbidden')
    import json as _json2
    from fastapi.responses import JSONResponse
    try:
        with open(_LOG_FILE, 'r', encoding='utf-8') as _lf:
            for raw in reversed(_lf.readlines()):
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    entry = _json2.loads(raw)
                except Exception:
                    continue
                if entry.get('log_id') == log_id:
                    return JSONResponse(entry.get('form', {}))
    except FileNotFoundError:
        pass
    raise HTTPException(status_code=404, detail='Entry not found')


# ── Nabídky: named variants of the order form, saved on the opportunity (setup_nabidky.py) ────────
# Saving never touches the order. A variant keeps what prices the job (types, materials, areas, windows,
# extras, grant on/off, popis díla, termíny); the client's personal data always come from the order.
_NABIDKA = 'x_cz_nabidka'
_NABIDKA_LIST_FIELDS = ['x_name', 'x_s_dotaci', 'x_polozky', 'x_cena_s_dph', 'x_dotace', 'x_konecna_cena',
                        'x_obchodnik_id', 'x_order_id', 'create_date']
_NABIDKA_SKIP = ('client_name', 'client_street', 'client_zip', 'client_city', 'client_email', 'client_phone',
                 'client_dob', 'smlouva_datum', 'kor_same', 'korespondencni_adresa', 'grant_enabled_val',
                 'remaining_grant_k_val')


def _nabidka_summary(f):
    import json as _json
    def num(v):
        try:
            x = float(v or 0)
        except (TypeError, ValueError):
            return ''
        return f'{x:g}'.replace('.', ',')
    mats = {'thermofloc': 'Thermofloc', 'supafil': 'Supafil', 'strikana': 'stříkaná'}
    parts = []
    for kind, label in (('roof', 'Střecha'), ('ceiling', 'Strop'), ('sikminy', 'Šikminy')):
        if f.get(f'has_{kind}'):
            parts.append(' '.join(p for p in (label, mats.get(f.get(f'material_{kind}') or '', ''),
                                              f"{num(f.get(f'qty_m2_{kind}'))} m²") if p))
    if f.get('has_windows'):
        try:
            ks = sum(int(i.get('ks') or 1) for i in _json.loads(f.get('okna_items') or '[]'))
        except Exception:
            ks = 0
        parts.append(f'Okna/dveře {ks} ks' if ks else 'Okna/dveře')
    for code, label in (('qty_5100', 'Pochozí plocha'), ('qty_5101', 'Lávka')):
        if f.get('has_ceiling') and float(f.get(code) or 0) > 0:
            parts.append(f'{label} {num(f.get(code))}')
    try:
        n_custom = len(_json.loads(f.get('custom_items') or '[]'))
    except Exception:
        n_custom = 0
    if n_custom:
        parts.append(f'Vlastní položky {n_custom}')
    return ' · '.join(parts)[:250]


def _nabidka_order(call, order_id):
    order = call('sale.order', 'read', [[order_id]], {'fields': ['opportunity_id', 'partner_id', 'user_id', 'currency_id']})
    if not order:
        raise HTTPException(status_code=404, detail=f'Objednávka {order_id} nenalezena')
    return order[0]


def _nabidka_check(call, nabidka_id, order_id):
    """The variant must belong to the opportunity of the order the form is open for."""
    order = _nabidka_order(call, order_id)
    rec = call(_NABIDKA, 'read', [[nabidka_id]], {'fields': ['x_lead_id']})
    if not rec or not order['opportunity_id'] or (rec[0]['x_lead_id'] or [None])[0] != order['opportunity_id'][0]:
        raise HTTPException(status_code=404, detail='Nabídka nenalezena')
    return rec[0]


def _nabidka_save(raw):
    import json as _json
    name = (raw.get('nabidka_name') or '').strip()[:120]
    if not name:
        raise HTTPException(status_code=400, detail='Zadejte název nabídky.')
    f = {k: raw.get(k, '') for k in _FORM_STRS}
    f.update({k: raw.get(k) or None for k in _FORM_NONES})
    f.update({k: float(raw.get(k) or 0) for k in _FORM_FLOATS})
    f.update(custom_items=raw.get('custom_items') or '[]', okna_items=raw.get('okna_items') or '[]')
    if not any(f.get(k) for k in ('has_roof', 'has_ceiling', 'has_sikminy', 'has_windows')):
        raise HTTPException(status_code=400, detail='Zadejte alespoň jeden typ práce.')
    missing = []
    for kind, label in (('roof', 'střechy'), ('ceiling', 'stropu'), ('sikminy', 'šikmin')):
        if f.get(f'has_{kind}'):
            if not f.get(f'material_{kind}'):
                missing.append(f'materiál {label}')
            try:
                area_ok = float(f.get(f'qty_m2_{kind}') or 0) > 0
            except ValueError:
                area_ok = False
            if not area_ok:
                missing.append(f'plochu {label}')
    if f.get('has_windows') and f.get('okna_items') in ('', '[]'):
        missing.append('alespoň jednu položku oken / dveří')
    if missing:
        raise HTTPException(status_code=400, detail='Doplňte ' + ', '.join(missing) + '.')
    grant_on = f.get('grant_enabled_val') not in ('', '0', 'false', 'False')
    if not grant_on:
        f['grant_amount'] = 0
    call = _odoo_call()
    order = _nabidka_order(call, int(raw.get('order_id')))
    if not order['opportunity_id']:
        raise HTTPException(status_code=400, detail='Objednávka nemá příležitost, nabídku nelze uložit.')
    c = _compute_order(call, f)
    if not c['lines']:
        raise HTTPException(status_code=400, detail='Formulář zatím nemá žádnou položku s cenou.')
    total = c['zaloha'] + c['doplatek']
    try:
        js_total = float(raw.get('js_total') or 0)
    except ValueError:
        js_total = 0
    if js_total and abs(js_total - total) > 2:  # Odoo rounding differs by at most 1 Kč
        logging.error(f'nabidka_save: form total {js_total} != computed {total} (order {raw.get("order_id")})')
        raise HTTPException(status_code=400, detail=f'Cena se neshoduje s formulářem (formulář {round(js_total)} Kč, výpočet {total} Kč). '
                                                    'Zkontrolujte vyplnění, nabídka nebyla uložena.')

    snap = {k: f[k] for k in _FORM_STRS + _FORM_NONES if k not in _NABIDKA_SKIP and f.get(k) not in (None, '')}
    snap.update({k: bool(f.get(k)) for k in ('has_roof', 'has_ceiling', 'has_sikminy', 'has_windows',
                                              'extra_5000a', 'extra_5000b', 'extra_5000c')})
    for k in ('termin_dokonceni', 'popis_dila', 'stavebni_pripravenost'):
        snap[k] = raw.get(k) or ''
        snap[f'{k}_manual'] = bool(raw.get(f'{k}_manual'))
    snap.update(custom_items=f['custom_items'], okna_items=f['okna_items'], grant_enabled=grant_on,
                termin_days=raw.get('termin_days_val') or '', termin_cond=raw.get('termin_cond_val') or '',
                js_total=raw.get('js_total') or '')
    new_id = call(_NABIDKA, 'create', [{
        'x_name': name, 'x_lead_id': order['opportunity_id'][0], 'x_order_id': order['id'],
        'x_partner_id': order['partner_id'] and order['partner_id'][0],
        'x_obchodnik_id': order['user_id'] and order['user_id'][0],
        'x_s_dotaci': 's_dotaci' if grant_on else 'bez_dotace',
        'x_currency_id': order['currency_id'] and order['currency_id'][0],
        'x_cena_s_dph': total, 'x_dotace': round(c['grant_amount']), 'x_konecna_cena': max(0, c['client_pays']),
        'x_polozky': _nabidka_summary(f), 'x_form_json': _json.dumps(snap, ensure_ascii=False),
    }])
    return {'id': new_id, 'name': name, 'total': total}


@app.post('/order-form/nabidky/save')
async def nabidka_save(request: Request):
    from fastapi.responses import JSONResponse
    raw = await request.form()
    if raw.get('key') != SERVICE_KEY:
        raise HTTPException(status_code=403, detail='Forbidden')
    try:
        return JSONResponse(await run_in_threadpool(_nabidka_save, raw))
    except HTTPException as e:
        return JSONResponse({'error': e.detail}, status_code=e.status_code)
    except Exception:
        logging.error('nabidka_save error:\n' + __import__('traceback').format_exc())
        return JSONResponse({'error': 'Nabídku se nepodařilo uložit.'}, status_code=500)


def _nabidka_list(order_id):
    call = _odoo_call()
    order = _nabidka_order(call, order_id)
    if not order['opportunity_id']:
        return []
    rows = call(_NABIDKA, 'search_read', [[('x_lead_id', '=', order['opportunity_id'][0])]],
                {'fields': _NABIDKA_LIST_FIELDS, 'order': 'id desc', 'limit': 50})
    return [{
        'id': r['id'], 'name': r['x_name'], 's_dotaci': r['x_s_dotaci'] == 's_dotaci', 'polozky': r['x_polozky'] or '',
        'total': r['x_cena_s_dph'], 'dotace': r['x_dotace'], 'konecna': r['x_konecna_cena'],
        'obchodnik': r['x_obchodnik_id'][1] if r['x_obchodnik_id'] else '',
        'order_name': r['x_order_id'][1] if r['x_order_id'] else '', 'created': (r['create_date'] or '')[:10],
    } for r in rows]


@app.get('/order-form/nabidky')
async def nabidka_list(order_id: int = Query(...), key: str = Query(...)):
    from fastapi.responses import JSONResponse
    if key != SERVICE_KEY:
        raise HTTPException(status_code=403, detail='Forbidden')
    return JSONResponse(await run_in_threadpool(_nabidka_list, order_id))


def _nabidka_load(nabidka_id, order_id):
    import json as _json
    call = _odoo_call()
    _nabidka_check(call, nabidka_id, order_id)
    rec = call(_NABIDKA, 'read', [[nabidka_id]], {'fields': ['x_name', 'x_form_json', 'x_cena_s_dph', 'create_date']})[0]
    form = _json.loads(rec['x_form_json'] or '{}')
    form['_nabidka'] = {'name': rec['x_name'], 'total': rec['x_cena_s_dph'], 'created': (rec['create_date'] or '')[:10]}
    return form


@app.get('/order-form/nabidky/{nabidka_id}')
async def nabidka_load(nabidka_id: int, order_id: int = Query(...), key: str = Query(...)):
    from fastapi.responses import JSONResponse
    if key != SERVICE_KEY:
        raise HTTPException(status_code=403, detail='Forbidden')
    return JSONResponse(await run_in_threadpool(_nabidka_load, nabidka_id, order_id))


def _nabidka_edit(nabidka_id, order_id, name=None):
    call = _odoo_call()
    _nabidka_check(call, nabidka_id, order_id)
    if name is None:
        call(_NABIDKA, 'unlink', [[nabidka_id]])
    else:
        call(_NABIDKA, 'write', [[nabidka_id], {'x_name': name}])
    return {'ok': True}


@app.post('/order-form/nabidky/{nabidka_id}/rename')
async def nabidka_rename(nabidka_id: int, order_id: int = Form(...), key: str = Form(...), name: str = Form('')):
    from fastapi.responses import JSONResponse
    if key != SERVICE_KEY:
        raise HTTPException(status_code=403, detail='Forbidden')
    name = name.strip()[:120]
    if not name:
        return JSONResponse({'error': 'Zadejte název nabídky.'}, status_code=400)
    return JSONResponse(await run_in_threadpool(_nabidka_edit, nabidka_id, order_id, name))


@app.post('/order-form/nabidky/{nabidka_id}/delete')
async def nabidka_delete(nabidka_id: int, order_id: int = Form(...), key: str = Form(...)):
    from fastapi.responses import JSONResponse
    if key != SERVICE_KEY:
        raise HTTPException(status_code=403, detail='Forbidden')
    return JSONResponse(await run_in_threadpool(_nabidka_edit, nabidka_id, order_id))


# ── Dodatek ke smlouvě o dílo ────────────────────────────────────────────────
# Same form as the order, minus the fields the dodatek template doesn't have. The order itself is never
# written to: lines and totals are computed here and kept on an x_cz_dodatek record (setup_dodatek.py).

_DODATEK_SEQ_CODE = 'lunastav.cz.dodatek'   # DCZ + yy + 4 digits, restarts every year
_CZK_ID = 9
_CUSTOM_UOM = {1: 'ks', 9: 'm', 11: 'm2'}
_DODATEK_ORDER_FIELDS = ['name', 'state', 'partner_id', 'opportunity_id', 'user_id', 'order_line',
                         'x_studio_datum_podpisu_smlouvy', 'x_studio_termin_zalohy_2',
                         'x_studio_zaloha_kc', 'x_studio_doplatek_kc', 'x_studio_vyse_dotace_kc',
                         'x_korespondencni_adresa']
# form fields as the order form posts them (FastAPI Form() defaults of order_form_post)
_FORM_FLOATS = ('eligible_roof', 'eligible_ceiling', 'eligible_sikminy',
                'discount_pct_roof', 'discount_pct_ceiling', 'grant_amount')
_FORM_NONES = ('material_roof', 'material_ceiling', 'material_sikminy', 'split', 'termin_zalohy_2')
_FORM_STRS = ('has_roof', 'has_ceiling', 'has_windows', 'has_sikminy',
              'qty_m2_roof', 'qty_m2_ceiling', 'qty_m2_sikminy', 'okna_prace',
              'extra_5000a', 'extra_5000b', 'extra_5000c',
              'qty_5100', 'qty_5101', 'thickness_roof', 'thickness_ceiling', 'thickness_sikminy',
              'client_name', 'client_street', 'client_zip', 'client_city', 'client_email', 'client_phone',
              'client_dob', 'grant_enabled_val', 'remaining_grant_k_val', 'smlouva_datum',
              'kor_same', 'korespondencni_adresa')


def _odoo_call():
    uid, models = odoo_connect()

    def call(model, method, args, kw=None):
        return models.execute_kw(ODOO_DB, uid, ODOO_API_KEY, model, method, args, kw or {})
    return call


def _cz_date(iso):
    m = re.match(r'(\d{4})-(\d{2})-(\d{2})', iso or '')
    return f'{m.group(3)}.{m.group(2)}.{m.group(1)}' if m else ''


def _iso_date(text):
    m = re.fullmatch(r'\s*(\d{1,2})\s*\.\s*(\d{1,2})\s*\.\s*(\d{4})\s*', text or '')
    if not m:
        return None
    try:
        return date(int(m.group(3)), int(m.group(2)), int(m.group(1))).isoformat()
    except ValueError:
        return None


def _write_client_patch(call, partner_id, patch, source, order_id=None):
    """Write the form's client changes to the contact; changed phone / date of birth get a note in the
    contact's chatter (and the order's, when given) with the old and new value."""
    old = call('res.partner', 'read', [[partner_id]], {'fields': ['phone', 'x_studio_datum_narozeni']})[0]
    call('res.partner', 'write', [[partner_id], patch])
    changes = []
    if 'phone' in patch and (old.get('phone') or '') != patch['phone']:
        changes.append(f'telefon „{old.get("phone") or "–"}" → „{patch["phone"]}"')
    if 'x_studio_datum_narozeni' in patch and old.get('x_studio_datum_narozeni') != patch['x_studio_datum_narozeni']:
        changes.append(f'datum narození {_cz_date(old.get("x_studio_datum_narozeni")) or "–"} → '
                       f'{_cz_date(patch["x_studio_datum_narozeni"])}')
    if not changes:
        return
    body = f'Údaje klienta upraveny z {source}: ' + '; '.join(changes) + '.'
    for model, rid in (('res.partner', partner_id), ('sale.order', order_id)):
        if rid:
            try:
                call(model, 'message_post', [[rid]], {'body': body, 'message_type': 'comment',
                                                      'subtype_xmlid': 'mail.mt_note'})
            except Exception:
                logging.error(f'Chatter note on {model} {rid} failed:\n' + __import__('traceback').format_exc())


def _dob_iso(text):
    """Date of birth from the form → ISO date; HTTP 400 when empty or not a real date
    (e.g. 00.00.0000, which Odoo rejects on the partner write at confirm)."""
    text = (text or '').strip()
    if not text:
        raise HTTPException(status_code=400, detail='Datum narození je povinné. Zadejte ho ve tvaru DD.MM.RRRR.')
    iso = _iso_date(text.replace('/', '.'))
    if not iso or iso < '1900-01-01':
        raise HTTPException(status_code=400, detail=f'Datum narození „{text}“ není platné datum. Zadejte ho ve tvaru DD.MM.RRRR.')
    return iso


def _error_html(title, tb):
    import html as _html
    return HTMLResponse(status_code=500, content=f"""<!doctype html>
<html><head><meta charset="utf-8"><title>Chyba</title></head>
<body style="font-family:monospace;padding:24px;background:#fff8f8;">
<h2 style="color:#c00;">{_html.escape(title)}</h2>
<pre style="background:#f5f5f5;padding:16px;border-radius:6px;overflow:auto;font-size:13px;">{_html.escape(tb)}</pre>
</body></html>""")


def _message_html(title, text, status=400):
    import html as _html
    return HTMLResponse(status_code=status, content=f"""<!doctype html>
<html><head><meta charset="utf-8"><title>{_html.escape(title)}</title></head>
<body style="font-family:Arial,sans-serif;text-align:center;padding:60px;color:#333;background:#f9f9f9;">
  <div style="background:#fff;border-radius:8px;padding:40px;max-width:520px;margin:auto;box-shadow:0 2px 8px rgba(0,0,0,.1);">
    <h2 style="margin:0 0 12px;">{_html.escape(title)}</h2>
    <p style="color:#555;font-size:14px;">{_html.escape(text)}</p>
  </div>
</body></html>""")


def _sign_link_html(sign_url):
    """Big ZOBRAZIT DOKUMENT button + QR code of the client's signing link."""
    if not sign_url:
        return ''
    qr_html = ''
    try:
        import segno as _segno
        buf = io.BytesIO()
        _segno.make(sign_url, error='H').save(buf, kind='svg', scale=6, border=2)
        qr_html = (f'<p style="margin-top:28px;color:#888;font-size:13px;">nebo naskenujte QR kód telefonem:</p>'
                   f'<div style="display:inline-block;padding:12px;background:#fff;border:1px solid #e0e0e0;'
                   f'border-radius:8px;margin-top:4px;">{buf.getvalue().decode("utf-8")}</div>')
    except Exception:
        pass
    return (f'<a href="{sign_url}" target="_blank" style="display:inline-block;margin-top:20px;padding:19px 42px;'
            f'background:#c8a840;color:#fff;text-decoration:none;border-radius:6px;font-size:22px;'
            f'font-weight:bold;letter-spacing:1px;">ZOBRAZIT DOKUMENT</a>{qr_html}')


def _dodatek_number_preview(call):
    """Number the next dodatek will get (not consumed)."""
    today = date.today().isoformat()
    rng = call('ir.sequence.date_range', 'search_read', [[
        ('sequence_id.code', '=', _DODATEK_SEQ_CODE), ('date_from', '<=', today), ('date_to', '>=', today)]],
        {'fields': ['number_next_actual'], 'limit': 1})
    return f'DCZ{date.today():%y}{(rng[0]["number_next_actual"] if rng else 1):04d}'


def _dodatek_number_take(call):
    number = call('ir.sequence', 'next_by_code', [_DODATEK_SEQ_CODE])
    if not number:
        raise RuntimeError(f'Číselná řada {_DODATEK_SEQ_CODE} v Odoo chybí (spusťte setup_dodatek.py).')
    return number


def _contract_signed_date(call, order):
    """Date the original contract was signed: completed sign request of the order, else its contract date."""
    reqs = call('sign.request', 'search_read', [[('reference', '=', order['name']), ('state', '=', 'signed')]],
                {'fields': ['completion_date'], 'order': 'id desc', 'limit': 1})
    if reqs and reqs[0].get('completion_date'):
        return str(reqs[0]['completion_date'])[:10]
    return order.get('x_studio_datum_podpisu_smlouvy') or ''


def _logged_form(order_id):
    """Form state of the latest order form / dodatek submitted for this order (orders_log.jsonl)."""
    import json as _json2
    form = None
    try:
        with open(_LOG_FILE, 'r', encoding='utf-8') as _lf:
            for raw in _lf:
                try:
                    entry = _json2.loads(raw)
                except Exception:
                    continue
                if str(entry.get('order_id')) == str(order_id) and entry.get('form'):
                    form = entry['form']
    except FileNotFoundError:
        pass
    return form


def _form_from_order(call, order):
    """Form values rebuilt from the order lines, for orders that never went through the logged form."""
    import json as _json2
    lines = call('sale.order.line', 'read', [order['order_line']], {'fields': [
        'product_id', 'name', 'product_uom_qty', 'product_uom_id', 'price_unit', 'display_type']})
    pids = list({ln['product_id'][0] for ln in lines if ln.get('product_id')})
    codes = {p['id']: (p.get('default_code') or '').upper()
             for p in call('product.product', 'read', [pids], {'fields': ['default_code']})} if pids else {}
    materials = {'3000': 'thermofloc', '3100': 'supafil', '3200': 'strikana'}
    kinds = {'A': 'roof', 'B': 'ceiling', 'C': 'sikminy'}
    f, custom, okna_rows = {}, [], []
    for ln in lines:
        if ln.get('display_type') or not ln.get('product_id'):
            continue
        code = codes.get(ln['product_id'][0], '')
        qty = ln.get('product_uom_qty') or 0
        q = str(int(qty)) if qty == int(qty) else str(qty)
        if code[:4] in materials and code[4:] in kinds:
            kind = kinds[code[4:]]
            f.update({f'has_{kind}': True, f'material_{kind}': materials[code[:4]], f'qty_m2_{kind}': q})
            th = re.search(r'(\d+)\s*cm', ln.get('name') or '')
            if th:
                f[f'thickness_{kind}'] = th.group(1)
        elif code in okna.ALL_CODES or code in ('4100', '4000A', '4000B', '4000C', '4001A', '4001B'):
            f['has_windows'] = True
            okna_rows.append({'code': code, 'name': ln.get('name') or '', 'qty': qty})
        elif code in ('5100', '5101'):  # free and paid part can be two lines
            total = float(f.get(f'qty_{code}') or 0) + qty
            f[f'qty_{code}'] = str(int(total)) if total == int(total) else str(round(total, 2))
        elif code in ('5000A', '5000B', '5000C'):
            f[f'extra_{code.lower()}'] = True
        elif code == 'XXX':
            uom = (ln.get('product_uom_id') or [1])[0]
            custom.append({'desc': ln.get('name') or '', 'qty': qty, 'unit': _CUSTOM_UOM.get(uom, 'ks'),
                           'price': ln.get('price_unit') or 0})
    if custom:
        f['custom_items'] = _json2.dumps(custom, ensure_ascii=False)
    # old windows priced per m² can't be read back: the section opens empty, to be entered in the calculator
    rebuilt = okna.rebuild_from_lines(okna_rows) if okna_rows else None
    if rebuilt:
        f['okna_items'] = _json2.dumps(rebuilt[0], ensure_ascii=False, separators=(',', ':'))
        f['okna_prace'] = _json2.dumps(rebuilt[1], ensure_ascii=False, separators=(',', ':'))
    zaloha, doplatek = order.get('x_studio_zaloha_kc') or 0, order.get('x_studio_doplatek_kc') or 0
    if zaloha + doplatek:
        pct = zaloha / (zaloha + doplatek) * 100
        f['split'] = min(('80-20', '60-40', '20-80', '0-100'), key=lambda s: abs(int(s.split('-')[0]) - pct))
    f['termin_zalohy_2'] = order.get('x_studio_termin_zalohy_2') or ''
    f['grant_enabled'] = bool(order.get('x_studio_vyse_dotace_kc'))
    kor = order.get('x_korespondencni_adresa') or ''
    f['kor_same'] = not kor or kor == KOR_SAME_TEXT
    f['korespondencni_adresa'] = '' if f['kor_same'] else kor
    addr = order.get('x_studio_adresa_realizace') or ''
    if addr and not addr.startswith('shodné'):
        f.update(addr_same=False, adresa_realizace=addr)
    termin = order.get('x_studio_termin_dokonceni_2') or ''
    if termin:
        m = re.fullmatch(r'do (45|90|150) dnů od (schválení dotace|podpisu smlouvy|obdržení zálohové platby ve výši (\d+) % z celkové ceny)', termin)
        if m and (not m.group(3) or m.group(3) == (f.get('split') or '').split('-')[0]):
            f['termin_days'] = m.group(1)
            if not m.group(3):
                f['termin_cond'] = 'dotace' if 'dotace' in m.group(2) else 'podpis'
        else:
            f.update(termin_dokonceni=termin, termin_dokonceni_manual=True)
    # a limited grant is recalculated from the same limit
    grant = order.get('x_studio_vyse_dotace_kc') or 0
    full = (2000 * (float(f.get('qty_m2_roof') or 0) + float(f.get('qty_m2_sikminy') or 0))
            + 750 * float(f.get('qty_m2_ceiling') or 0)
            + (8000 * okna.plocha_m2(okna.normalize_items(rebuilt[0])) if rebuilt else 0))
    if 0 < grant < full - 1:
        f['remaining_grant_k'] = str(int(grant))
    # shown as they are if they differ from what the form would generate
    f['popis_dila_stored'] = order.get('x_studio_popis_dila') or ''
    f['stavebni_stored'] = order.get('x_studio_stavebni_pripravenost') or ''
    return f


def _form_matches_order(form, rebuilt):
    """Does a saved form state still describe the order (rebuilt from its lines)? Lines edited by hand in Odoo → no."""
    import json as _json2

    def num(v):
        return round(float(v or 0), 2)
    for kind in ('roof', 'ceiling', 'sikminy'):
        if bool(form.get(f'has_{kind}')) != bool(rebuilt.get(f'has_{kind}')):
            return False
        if rebuilt.get(f'has_{kind}') and (form.get(f'material_{kind}') != rebuilt.get(f'material_{kind}')
                                           or num(form.get(f'qty_m2_{kind}')) != num(rebuilt.get(f'qty_m2_{kind}'))):
            return False
    if rebuilt.get('has_ceiling') and any(num(form.get(q)) != num(rebuilt.get(q)) for q in ('qty_5100', 'qty_5101')):
        return False
    if rebuilt.get('has_roof') and any(bool(form.get(x)) != bool(rebuilt.get(x)) for x in ('extra_5000a', 'extra_5000b', 'extra_5000c')):
        return False
    if len(_json2.loads(form.get('custom_items') or '[]')) != len(_json2.loads(rebuilt.get('custom_items') or '[]')):
        return False
    if bool(form.get('has_windows')) != bool(rebuilt.get('has_windows')):
        return False
    if rebuilt.get('has_windows'):
        if not rebuilt.get('okna_items'):
            return False

        def rows(state):
            items = okna.normalize_items(_json2.loads(state['okna_items']))
            return sorted((r['code'], r['name'], num(r['qty'])) for r in okna.lines(items, _json2.loads(state.get('okna_prace') or '{}')))
        try:
            return rows(form) == rows(rebuilt)
        except (okna.CenikError, ValueError, KeyError, TypeError):
            return False
    return True


def _order_form_prefill(call, order_id, order):
    """Form values for an order that already has lines: its latest saved form state if that still matches the
    order, else rebuilt from the lines."""
    import json as _json2
    entry = None
    try:
        with open(_LOG_FILE, 'r', encoding='utf-8') as _lf:
            for raw in _lf:
                try:
                    row = _json2.loads(raw)
                except Exception:
                    continue
                if str(row.get('order_id')) == str(order_id) and row.get('form') and row.get('kind') in (None, 'preview'):
                    entry = row
    except FileNotFoundError:
        pass
    rebuilt = _form_from_order(call, order)
    form = dict(entry['form']) if entry and _form_matches_order(entry['form'], rebuilt) else None
    if form is None:
        form = rebuilt
    else:
        # email, phone and date of birth reach the contact on confirm: only an unconfirmed preview still knows newer ones
        if entry.get('kind') != 'preview':
            for field in ('client_email', 'client_phone', 'client_dob'):
                form.pop(field, None)
    if order.get('x_objednavka_s_dotaci'):
        form['grant_enabled'] = order['x_objednavka_s_dotaci'] == 's_dotaci'
    elif not order.get('x_studio_vyse_dotace_kc'):
        form['grant_enabled'] = False
    return form


def _round_half_up(value):
    """Odoo's float_round to 0.01 (halves away from zero, tolerant of binary representation error)."""
    from decimal import Decimal, ROUND_HALF_UP
    return float(Decimal(repr(value)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP))


def _dodatek_lines(call, vals_list):
    """sale.order.line-like dicts for the PDF (what Odoo would compute for these create values) + totals."""
    pids = list({v['product_id'] for v in vals_list})
    prods = {p['id']: p for p in call('product.product', 'read', [pids],
                                      {'fields': ['display_name', 'default_code', 'uom_id', 'taxes_id']})}
    uom_ids = {v.get('product_uom_id') or prods[v['product_id']]['uom_id'][0] for v in vals_list}
    uoms = {u['id']: u['name'] for u in call('uom.uom', 'read', [list(uom_ids)], {'fields': ['name']})}
    tax_ids = list({t for p in prods.values() for t in p['taxes_id']})
    taxes = {t['id']: t for t in call('account.tax', 'read', [tax_ids], {
        'fields': ['amount', 'amount_type', 'price_include', 'company_id']})} if tax_ids else {}
    lines, base_per_group, base_per_tax = [], {}, {}
    for v in vals_list:
        p = prods[v['product_id']]
        qty, price, disc = float(v['product_uom_qty']), float(v['price_unit']), float(v.get('discount') or 0)
        base = price * (1 - disc / 100) * qty
        line_taxes = [t for t in p['taxes_id'] if t in taxes and (taxes[t]['company_id'] or [1])[0] == 1]
        if any(taxes[t]['amount_type'] != 'percent' or taxes[t]['price_include'] for t in line_taxes):
            raise RuntimeError(f'Produkt {p["display_name"]} má daň, kterou dodatek neumí spočítat.')
        uom_id = v.get('product_uom_id') or p['uom_id'][0]
        lines.append({'product_id': [p['id'], p['display_name']], 'code': p.get('default_code') or '',
                      'name': v.get('name') or p['display_name'], 'product_uom_qty': qty,
                      'product_uom_id': [uom_id, uoms.get(uom_id, '')], 'price_unit': price,
                      'discount': disc, 'price_subtotal': _round_half_up(base)})
        group = tuple(sorted(line_taxes))
        base_per_group[group] = base_per_group.get(group, 0.0) + base
        for t in line_taxes:
            base_per_tax[t] = base_per_tax.get(t, 0.0) + base
    # Odoo's order totals with taxes rounded globally: unrounded line amounts, one rounding per tax group
    untaxed = _round_half_up(sum(_round_half_up(b) for b in base_per_group.values()))
    tax = _round_half_up(sum(_round_half_up(b * taxes[t]['amount'] / 100) for t, b in base_per_tax.items()))
    return lines, {'amount_untaxed': untaxed, 'amount_tax': tax, 'amount_total': _round_half_up(untaxed + tax)}


def _crm_info(call, order):
    info = {'opportunity': '', 'tipar': '', 'obchodnik': '', 'tipar_partner_id': None,
            'salesperson_partner_id': None, 'lead_id': None}
    if order.get('opportunity_id'):
        lead = call('crm.lead', 'read', [[order['opportunity_id'][0]]], {'fields': ['name', 'user_id', 'x_studio_tipar_3']})
        if lead:
            lead = lead[0]
            info.update(lead_id=lead['id'], opportunity=lead.get('name') or '',
                        obchodnik=(lead.get('user_id') or [None, ''])[1] or '',
                        tipar=(lead.get('x_studio_tipar_3') or [None, ''])[1] or '')
            tipar_uid = (lead.get('x_studio_tipar_3') or [None])[0]
            if tipar_uid:
                tu = call('res.users', 'read', [[tipar_uid]], {'fields': ['partner_id']})
                if tu:
                    info['tipar_partner_id'] = tu[0]['partner_id'][0]
    if order.get('user_id'):
        su = call('res.users', 'read', [[order['user_id'][0]]], {'fields': ['partner_id']})
        if su:
            info['salesperson_partner_id'] = su[0]['partner_id'][0]
    return info


def _partner_for_document(call, partner_id, f):
    """Client as printed on the document (form values win) + the changes to write back on confirm."""
    partner = call('res.partner', 'read', [[partner_id]], {'fields': [
        'name', 'street', 'zip', 'city', 'email', 'phone', 'x_studio_datum_narozeni']})[0]
    for field in ('name', 'street', 'zip', 'city'):
        if f.get(f'client_{field}'):
            partner[field] = f[f'client_{field}']
    patch = {}
    if f.get('client_email'):
        patch['email'] = f['client_email']
    if f.get('client_phone') and f['client_phone'].strip() != (partner.get('phone') or '').strip():
        patch['phone'] = f['client_phone'].strip()  # the form wins (also over a phone already in Odoo)
    dob = _dob_iso(f.get('client_dob'))
    if dob != partner.get('x_studio_datum_narozeni'):
        patch['x_studio_datum_narozeni'] = dob  # the form wins (also over a date already in Odoo)
    partner.update(patch)
    if not partner.get('email') or '@' not in partner['email']:
        raise HTTPException(status_code=400, detail='E-mail klienta je povinný pro odeslání dodatku k podpisu.')
    return partner, patch


@app.get('/dodatek-form', response_class=HTMLResponse)
def dodatek_form_get(order_id: int = Query(...), key: str = Query(...), test: int = Query(0), draft: str = Query(None)):
    if key != SERVICE_KEY:
        raise HTTPException(status_code=401, detail='Unauthorized')
    import json as _json2
    call = _odoo_call()
    orders = call('sale.order', 'read', [[order_id]], {'fields': _DODATEK_ORDER_FIELDS})
    if not orders:
        raise HTTPException(status_code=404, detail=f'Objednávka {order_id} nenalezena')
    order = orders[0]
    if order['state'] not in ('sent', 'sale'):
        return _message_html('Dodatek nelze vytvořit',
                             f'K objednávce {order["name"]} zatím nebyla odeslána smlouva. '
                             'Dodatek lze vytvořit jen ke smlouvě, která už byla odeslána nebo podepsána.')

    p = call('res.partner', 'read', [[order['partner_id'][0]]], {'fields': [
        'name', 'email', 'phone', 'street', 'zip', 'city', 'x_studio_datum_narozeni']})[0] if order['partner_id'] else {}
    ctx = {
        'mode': 'dodatek', 'order_id': order_id, 'order_name': order['name'], 'key': key, 'test': test,
        'partner_name': p.get('name') or '', 'partner_street': p.get('street') or '', 'partner_zip': p.get('zip') or '',
        'partner_city': p.get('city') or '', 'partner_email': p.get('email') or '', 'partner_phone': p.get('phone') or '',
        'partner_dob': _cz_date(p.get('x_studio_datum_narozeni') or ''),
        'zastavena_plocha': '', 'remaining_grant_k': '250000',
        'smlouva_datum': _cz_date(_contract_signed_date(call, order)),
    }
    if order.get('opportunity_id'):
        lead = call('crm.lead', 'read', [[order['opportunity_id'][0]]], {'fields': ['name', 'x_studio_zastavena_plocha']})
        if lead:
            ctx['zastavena_plocha'] = lead[0].get('x_studio_zastavena_plocha') or ''
            m = re.search(r'->\$(\d+)', lead[0]['name'] or '')
            if m:
                ctx['remaining_grant_k'] = str(int(m.group(1)) * 1000)

    form = _drafts.get(draft, {}).get('form') if draft else None
    if form:
        for field in ('name', 'street', 'zip', 'city', 'email', 'phone', 'dob'):
            if form.get(f'client_{field}'):
                ctx[f'partner_{field}'] = form[f'client_{field}']
        ctx['smlouva_datum'] = form.get('smlouva_datum') or ctx['smlouva_datum']
    else:
        form = _logged_form(order_id) or _form_from_order(call, order)
        form = {k: v for k, v in form.items() if not k.startswith('client_')}  # contact comes from the partner
    if 'remaining_grant_k' in form:
        ctx['remaining_grant_k'] = form['remaining_grant_k']
    ctx['draft_json'] = _json2.dumps(form, ensure_ascii=True).replace('</', '<\\/')
    return _form_page(ctx)


@app.get('/dodatek-form/from-lead', response_class=HTMLResponse)
def dodatek_form_from_lead(lead_id: int = Query(...), key: str = Query(...), test: int = Query(0)):
    """"Nový dodatek" on the opportunity: straight to the dodatek form of its order with a contract
    (sent or signed); a choice when there are several."""
    if key != SERVICE_KEY:
        raise HTTPException(status_code=401, detail='Unauthorized')
    import html as _html
    from urllib.parse import urlencode
    call = _odoo_call()
    orders = call('sale.order', 'search_read', [[('opportunity_id', '=', lead_id), ('state', 'in', ['sent', 'sale'])]],
                  {'fields': ['name', 'state', 'partner_id', 'amount_total', 'date_order', 'x_cz_dodatek_ids'],
                   'order': 'id desc'})
    link = lambda oid: '/dodatek-form?' + urlencode({'order_id': oid, 'key': key, 'test': test})
    if len(orders) == 1:
        return RedirectResponse(link(orders[0]['id']), status_code=303)
    if not orders:
        return _message_html('Dodatek nelze vytvořit',
                             'Příležitost nemá žádnou objednávku se smlouvou (stav Objednávka odeslána nebo '
                             'Objednávka podepsána). Dodatek se vystavuje ke smlouvě, která už byla odeslána nebo podepsána.')
    states = {'sent': ('Objednávka odeslána', '#7a3e8a'), 'sale': ('Objednávka podepsána', '#2a7a3e')}
    rows = []
    for o in orders:
        label, color = states[o['state']]
        dodatky = len(o.get('x_cz_dodatek_ids') or [])
        rows.append(
            f'<a class="row" href="{_html.escape(link(o["id"]))}">'
            f'<span class="name">{_html.escape(o["name"])}</span>'
            f'<span class="state" style="background:{color}">{label}</span>'
            f'<span class="meta">{_html.escape((o["partner_id"] or [0, ""])[1])} · {_cz_date(str(o["date_order"])[:10])}'
            f'{f" · dodatky: {dodatky}" if dodatky else ""}</span>'
            f'<span class="amount">{o["amount_total"]:,.0f} Kč</span></a>'.replace(',', '\xa0'))
    return f"""<!doctype html>
<html lang="cs"><head><meta charset="utf-8"><title>Nový dodatek — výběr objednávky</title>
<style>
body{{font-family:Arial,sans-serif;background:#f5f5f5;color:#333;margin:0;padding:20px}}
.card{{background:#fff;border-radius:8px;padding:28px;max-width:620px;margin:auto;box-shadow:0 2px 8px rgba(0,0,0,.12)}}
h2{{margin:0 0 6px;font-size:20px}} p{{color:#666;font-size:14px;margin:0 0 18px}}
.row{{display:grid;grid-template-columns:auto auto 1fr auto;gap:10px;align-items:center;padding:12px 14px;border:1px solid #e3e3e3;
     border-radius:6px;margin-bottom:8px;text-decoration:none;color:#333}}
.row:hover{{border-color:#c8a840;background:#fffbf0}}
.name{{font-weight:bold;font-size:15px}} .state{{color:#fff;font-size:12px;padding:2px 8px;border-radius:10px;white-space:nowrap}}
.meta{{font-size:12px;color:#888}} .amount{{font-weight:bold;white-space:nowrap}}
@media (max-width:520px){{.row{{grid-template-columns:1fr auto}} .meta{{grid-column:1/-1}}}}
</style></head>
<body><div class="card">
  <h2>Nový dodatek</h2>
  <p>Příležitost má více objednávek se smlouvou. Vyberte objednávku, ke které se dodatek vystaví.</p>
  {''.join(rows)}
</div></body></html>"""


@app.post('/dodatek-form', response_class=HTMLResponse)
async def dodatek_form_post(request: Request):
    raw = await request.form()
    if raw.get('key') != SERVICE_KEY:
        raise HTTPException(status_code=401, detail='Unauthorized')
    f = {k: raw.get(k, '') for k in _FORM_STRS}
    f.update({k: raw.get(k) or None for k in _FORM_NONES})
    f.update({k: float(raw.get(k) or 0) for k in _FORM_FLOATS})
    f.update(order_id=int(raw.get('order_id')), key=raw.get('key'), test=int(raw.get('test') or 0),
             custom_items=raw.get('custom_items') or '[]', okna_items=raw.get('okna_items') or '[]')
    import traceback as _tb
    try:
        return await run_in_threadpool(_dodatek_preview, f)
    except HTTPException:
        raise
    except Exception:
        logging.error('dodatek_form_post error:\n' + _tb.format_exc())
        return _error_html('Chyba při zpracování dodatku', _tb.format_exc())


def _dodatek_preview(f):
    import uuid as _uuid, time as _time
    call = _odoo_call()
    order = call('sale.order', 'read', [[f['order_id']]], {'fields': _DODATEK_ORDER_FIELDS})[0]
    if not any(f.get(k) for k in ('has_roof', 'has_ceiling', 'has_sikminy', 'has_windows')):
        raise HTTPException(status_code=400, detail='Zadejte alespoň jeden typ práce')
    smlouva_datum = _iso_date(f.get('smlouva_datum'))
    if not smlouva_datum:
        raise HTTPException(status_code=400, detail='Neplatné datum uzavření původní smlouvy (DD.MM.RRRR).')

    c = _compute_order(call, f)
    lines, totals = _dodatek_lines(call, c['lines'])
    partner, patch = _partner_for_document(call, order['partner_id'][0], f)
    doc_order = {
        'name': order['name'], **totals,
        'x_studio_zaloha_kc': c['zaloha'], 'x_studio_doplatek_kc': c['doplatek'],
        'x_studio_termin_zalohy_2': f.get('termin_zalohy_2') or '',
        'x_studio_vyse_dotace_kc': round(c['grant_amount']),
        'x_studio_cena_po_odecteni_dotace': max(0, c['client_pays']),
        'x_studio_float_field_45q_1jsh2tmcd': c['insul_area'],
        'x_studio_datum_podpisu_smlouvy': date.today().isoformat(),
        'x_korespondencni_adresa': kor_adresa_value(f.get('kor_same'), f.get('korespondencni_adresa')),
    }
    number = _dodatek_number_preview(call)
    pdf_bytes = generate_dodatek(doc_order, partner, lines, number, order['name'], smlouva_datum)

    cutoff = _time.time() - 7200
    for k in [k for k, v in list(_drafts.items()) if v.get('created', 0) < cutoff]:
        _drafts.pop(k, None)
    token = _uuid.uuid4().hex
    form_snapshot = {k: f[k] for k in _FORM_STRS + _FORM_NONES if f.get(k) not in (None, '')}
    form_snapshot.update({k: bool(f.get(k)) for k in (
        'has_roof', 'has_ceiling', 'has_sikminy', 'has_windows',
        'extra_5000a', 'extra_5000b', 'extra_5000c', 'kor_same')})
    form_snapshot.update(custom_items=f['custom_items'], okna_items=f['okna_items'],
                         grant_enabled=f.get('grant_enabled_val') not in ('', '0', 'false', 'False'),
                         remaining_grant_k=f.get('remaining_grant_k_val') or '')
    _drafts[token] = {
        'created': _time.time(), 'kind': 'dodatek', 'order_id': f['order_id'], 'order': order, 'test': f['test'],
        'number': number, 'smlouva_datum': smlouva_datum, 'pdf_bytes': pdf_bytes,
        'doc_order': doc_order, 'lines': lines, 'partner': partner, 'patch': patch, 'calc': c,
        'termin_zalohy_2': f.get('termin_zalohy_2') or '', 'form': form_snapshot,
    }

    import html as _html
    from pypdf import PdfReader as _PdfReader
    key = f['key']
    # pages as images, like the contract preview (iOS Safari shows only the first page of an embedded PDF)
    pages_html = ''.join(
        f'<img src="/order-form/preview-page/{token}/{i}?key={key}" alt="Strana {i + 1}" loading="lazy">'
        for i in range(len(_PdfReader(io.BytesIO(pdf_bytes)).pages)))
    t_banner =('<div style="background:#c00;color:#fff;font-size:12px;font-weight:bold;text-align:center;'
                'padding:4px 8px;border-radius:4px;margin-bottom:12px;">TEST REŽIM</div>') if f['test'] else ''
    return f"""<!doctype html>
<html><head><meta charset="utf-8"><title>Náhled dodatku &mdash; {_html.escape(order['name'])}</title>
<style>
*,*::before,*::after{{box-sizing:border-box}}
body{{font-family:Arial,sans-serif;background:#f5f5f5;color:#333;margin:0;padding:20px}}
.card{{background:#fff;border-radius:8px;padding:24px;max-width:880px;margin:auto;box-shadow:0 2px 8px rgba(0,0,0,.12)}}
h2{{margin:0 0 4px;font-size:20px}}
.sub{{color:#888;font-size:13px;margin-bottom:8px}}
.info{{font-size:13px;color:#555;margin:0 0 16px;padding:10px 14px;background:#fffbf0;border:1px solid #f0e0a0;border-radius:6px}}
.pages img{{width:100%;border:1px solid #ddd;border-radius:4px;display:block;margin-top:12px;background:#fff}}
.pdf-link{{display:inline-block;font-size:13px;color:#8a6d1a}}
.actions{{display:flex;gap:12px;margin-top:20px;flex-wrap:wrap;align-items:center}}
.btn-back{{padding:12px 24px;font-size:15px;border:2px solid #999;border-radius:6px;background:#fff;color:#555;cursor:pointer;text-decoration:none;font-weight:500}}
.btn-back:hover{{background:#f5f5f5}}
.btn-ok{{padding:12px 28px;font-size:15px;background:#c8a840;color:#fff;border:none;border-radius:6px;cursor:pointer;font-weight:bold}}
.btn-ok:hover{{background:#b5942e}}
</style></head>
<body><div class="card">
  {t_banner}
  <h2>Náhled dodatku</h2>
  <div class="sub">{_html.escape(partner.get('name', ''))} &middot; dodatek {number} ke smlouvě {_html.escape(order['name'])}</div>
  <div class="info">Zkontrolujte vygenerovaný dodatek. Pokud je vše v pořádku, klikněte na
    <strong>Potvrdit a odeslat k podpisu</strong> &mdash; teprve poté bude dodatek odeslán klientovi.
    Objednávka v Odoo se nemění.</div>
  <a class="pdf-link" href="/order-form/preview-pdf/{token}?key={key}" target="_blank">Otevřít PDF</a>
  <div class="pages">{pages_html}</div>
  <div class="actions">
    <a href="/dodatek-form?order_id={f['order_id']}&key={key}&test={f['test']}&draft={token}" class="btn-back">&#8592; Zpět na formulář</a>
    <form method="post" action="/dodatek-form/confirm" style="margin:0">
      <input type="hidden" name="key" value="{key}">
      <input type="hidden" name="token" value="{token}">
      <button type="submit" class="btn-ok">&#10003; Potvrdit a odeslat k podpisu</button>
    </form>
  </div>
</div></body></html>"""


@app.post('/dodatek-form/confirm', response_class=HTMLResponse)
def dodatek_form_confirm(token: str = Form(...), key: str = Form(...)):
    if key != SERVICE_KEY:
        raise HTTPException(status_code=401, detail='Unauthorized')
    draft = _drafts.pop(token, None)
    if not draft or draft.get('kind') != 'dodatek':
        raise HTTPException(status_code=400,
                            detail='Relace vypršela nebo nebyla nalezena. Vraťte se na formulář a odešlete znovu.')
    import traceback as _tb
    try:
        return _dodatek_confirm(draft)
    except Exception:
        logging.error('dodatek_form_confirm error:\n' + _tb.format_exc())
        return _error_html('Chyba při potvrzování dodatku', _tb.format_exc())


def _dodatek_confirm(draft):
    import datetime as _dt, html as _html, uuid as _uuid
    call = _odoo_call()
    order, partner, test = draft['order'], draft['partner'], draft['test']
    c, lines, doc_order = draft['calc'], draft['lines'], draft['doc_order']

    number = _dodatek_number_take(call)
    pdf_bytes = draft['pdf_bytes']
    if number != draft['number']:  # someone else confirmed a dodatek in the meantime
        pdf_bytes = generate_dodatek(doc_order, partner, lines, number, order['name'], draft['smlouva_datum'])

    if draft['patch']:
        _write_client_patch(call, order['partner_id'][0], draft['patch'], f'formuláře dodatku ({number})')
    client = partner.get('name', '')
    doc_prefix = f'{client} - {number}' if client else number
    att_id = call('ir.attachment', 'create', [{
        'name': f'Dodatek_{doc_prefix}.pdf', 'res_model': 'sale.order', 'res_id': order['id'], 'type': 'binary',
        'datas': base64.b64encode(pdf_bytes).decode(), 'mimetype': 'application/pdf'}])

    crm = _crm_info(call, order)
    req_id, sign_url, sign_error = None, None, ''
    try:
        req_id, sign_url = _create_sign_request(
            call, pdf_bytes, number, order['partner_id'][0], partner.get('email', ''),
            company_partner_id=_SIGN_TEST_PARTNER_ID if test else _SIGN_COMPANY_PARTNER_ID,
            company_email=_SIGN_TEST_EMAIL if test else _SIGN_COMPANY_EMAIL,
            salesperson_partner_id=crm['salesperson_partner_id'], client_name=client,
            crm_opportunity=crm['opportunity'], crm_tipar=crm['tipar'], crm_obchodnik=crm['obchodnik'],
            tipar_partner_id=crm['tipar_partner_id'],
            subject=f'LUNASTAV - dodatek {number} ke SOD {order["name"]}' + (f' pro {client}' if client else ''),
            extra_vals={'x_cz_dodatek_cislo': number, 'x_cz_smlouva_cislo': order['name']},
        )
        call('sale.order', 'message_post', [[order['id']]], {
            'body': (f'Dodatek {number} odeslán k podpisu. Čeká na podpis: {client} (Objednatel), '
                     'Lukáš Najman, LUNASTAV CZ s.r.o. (Zhotovitel).'),
            'message_type': 'comment', 'subtype_xmlid': 'mail.mt_note'})
    except Exception as exc:
        logging.error('dodatek sign request failed:\n' + __import__('traceback').format_exc())
        sign_error = str(exc)

    summary = price_summary(doc_order, lines)
    try:
        call('x_cz_dodatek', 'create', [{
            'x_name': number, 'x_order_id': order['id'], 'x_partner_id': order['partner_id'][0],
            'x_lead_id': crm['lead_id'] or False, 'x_stav': 'odeslano' if req_id else 'chyba', 'x_test': bool(test),
            'x_datum_odeslani': _dt.datetime.now(_dt.timezone.utc).strftime('%Y-%m-%d %H:%M:%S'),
            'x_smlouva_cislo': order['name'], 'x_smlouva_datum': draft['smlouva_datum'], 'x_klient_jmeno': client,
            'x_currency_id': _CZK_ID,
            'x_cena_pred_slevou': summary['price_without_discount'], 'x_sleva_pct': summary['discount_pct'],
            'x_sleva': summary['discount'], 'x_cena_bez_dph': doc_order['amount_untaxed'],
            'x_dph': doc_order['amount_tax'], 'x_cena_s_dph': doc_order['amount_total'],
            'x_dotace': doc_order['x_studio_vyse_dotace_kc'], 'x_konecna_cena': doc_order['x_studio_cena_po_odecteni_dotace'],
            'x_zaloha': c['zaloha'], 'x_doplatek': c['doplatek'], 'x_zaloha_pct': c['split_pct'][0],
            'x_termin_zalohy': draft['termin_zalohy_2'],
            'x_sign_request_id': req_id or False, 'x_pdf_id': att_id,
            'x_line_ids': [(0, 0, {
                'x_name': re.sub(r'^\[.+?\]\s*', '', ln['name']), 'x_sequence': i, 'x_kod': ln['code'],
                'x_mnozstvi': ln['product_uom_qty'], 'x_jednotka': ln['product_uom_id'][1],
                'x_currency_id': _CZK_ID, 'x_jednotkova_cena': ln['price_unit'], 'x_sleva_pct': ln['discount'],
                'x_celkem': ln['price_subtotal'],
            }) for i, ln in enumerate(lines)],
        }])
    except Exception:
        logging.error('x_cz_dodatek record not saved:\n' + __import__('traceback').format_exc())

    try:
        _append_log_entry({
            'log_id': _uuid.uuid4().hex, 'kind': 'dodatek', 'dodatek_cislo': number,
            'order_id': order['id'], 'order_name': order['name'], 'partner_name': client,
            'opportunity_name': crm['opportunity'], 'salesperson': crm['obchodnik'],
            'created_at': _dt.datetime.now().isoformat(timespec='seconds'), 'form': draft['form'],
        })
    except Exception as exc:
        logging.error(f'Log append failed: {exc}')

    note = (f'<p style="color:#c55;font-size:13px;margin:8px 0 0;">Chyba při odesílání k podpisu: '
            f'{_html.escape(sign_error)}</p>') if sign_error else ''
    return f"""<!doctype html>
<html><head><meta charset="utf-8"><title>Dodatek vytvořen</title></head>
<body style="font-family:Arial,sans-serif;text-align:center;padding:60px;color:#333;background:#f9f9f9;">
  <div style="background:#fff;border-radius:8px;padding:40px;max-width:520px;margin:auto;box-shadow:0 2px 8px rgba(0,0,0,.1);">
    <div style="font-size:56px;margin-bottom:12px;">&#10003;</div>
    <h2 style="margin:0 0 8px;">Dodatek vytvořen</h2>
    <p style="color:#555;font-size:14px;margin:0;">{number} ke smlouvě {_html.escape(order['name'])}</p>
    {note}
    {_sign_link_html(sign_url)}
    <p style="margin-top:24px;"><a href="{ODOO_URL}/odoo/sales/{order['id']}" style="color:#aaa;font-size:13px;">Zpět do Odoo</a></p>
  </div>
</body></html>"""


# @app.get('/verify/{sign_id}/{partner_id}/{token}', response_class=HTMLResponse)
# def verify_get(sign_id: int, partner_id: int, token: str): ...
#
# @app.post('/verify/{sign_id}/{partner_id}/{token}', response_class=HTMLResponse)
# async def verify_post(sign_id: int, partner_id: int, token: str, code: str = Form(...)): ...


@app.get('/download-attachments')
def download_attachments(model: str, record_id: int, key: str):
    if key != SERVICE_KEY:
        raise HTTPException(status_code=403, detail='Forbidden')

    uid, models = odoo_connect()
    def call(odoo_model, method, args, kw={}):
        return models.execute_kw(ODOO_DB, uid, ODOO_API_KEY, odoo_model, method, args, kw)

    record = call(model, 'read', [[record_id]], {'fields': ['name']})
    if not record:
        raise HTTPException(status_code=404, detail='Záznam nenalezen')
    record_name = record[0]['name']

    # Includes chatter attachments — those have message_id set and are excluded from
    # the Dokumenty smart-button count, but are real ir.attachment records.
    attachments = call('ir.attachment', 'search_read',
                       [[('res_model', '=', model), ('res_id', '=', record_id)]],
                       {'fields': ['name', 'datas', 'mimetype']})
    if not attachments:
        raise HTTPException(status_code=404, detail='Žádné přílohy nenalezeny')

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as zf:
        seen = {}
        for att in attachments:
            if not att.get('datas'):
                continue
            fname = att['name'] or 'priloha'
            if fname in seen:
                seen[fname] += 1
                base, _, ext = fname.rpartition('.')
                fname = f'{base}_{seen[fname]}.{ext}' if ext else f'{fname}_{seen[fname]}'
            else:
                seen[fname] = 0
            zf.writestr(fname, base64.b64decode(att['datas']))
    buf.seek(0)

    safe_name = re.sub(r'[^\w\-]', '_', record_name, flags=re.ASCII)
    return StreamingResponse(
        buf,
        media_type='application/zip',
        headers={'Content-Disposition': f'attachment; filename="prilohy_{safe_name}.zip"'},
    )


@app.get('/health')
def health():
    return {'status': 'ok'}

@app.get('/podpisano', response_class=HTMLResponse)
def sign_success():
    return HTMLResponse(content="""<!DOCTYPE html>
<html lang="cs">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Dokument podepsán – LUNASTAV</title>
<style>
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body {
    font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;
    background: #f5f5f5;
    min-height: 100vh;
    display: flex;
    align-items: center;
    justify-content: center;
    padding: 24px;
  }
  .card {
    background: #fff;
    border-radius: 12px;
    box-shadow: 0 4px 24px rgba(0,0,0,0.10);
    padding: 48px 40px;
    max-width: 480px;
    width: 100%;
    text-align: center;
  }
  .icon {
    width: 72px; height: 72px;
    background: #e8f5e9;
    border-radius: 50%;
    display: flex; align-items: center; justify-content: center;
    margin: 0 auto 24px;
    font-size: 36px;
  }
  h1 { font-size: 1.6rem; color: #1a1a1a; margin-bottom: 12px; }
  p  { font-size: 1rem; color: #555; line-height: 1.6; margin-bottom: 8px; }
  .logo { margin-top: 36px; }
  .logo a { color: #c8a840; font-weight: 600; text-decoration: none; font-size: 1.05rem; }
  .logo a:hover { text-decoration: underline; }
  .divider { border: none; border-top: 1px solid #eee; margin: 32px 0; }
  .contact { font-size: 0.9rem; color: #888; }
  .contact a { color: #555; }
</style>
</head>
<body>
<div class="card">
  <div class="icon">&#10003;</div>
  <h1>Dokument byl úspěšně podepsán</h1>
  <p>Děkujeme! Podepsaný dokument obdržíte e-mailem.</p>
  <hr class="divider">
  <div class="logo">
    <a href="https://www.lunastav.cz/">www.lunastav.cz</a>
  </div>
</div>
</body>
</html>""")
