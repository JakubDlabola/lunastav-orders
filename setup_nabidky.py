"""
Nabídky (saved variants of the order form) — Odoo side of /order-form/nabidky in app.py.

A salesperson saves the filled-in order form as a named variant ("Varianta A – jen strop") without
creating or changing an order; later they load it back into the form and create the order from it.
Variants belong to the opportunity of the order the form was opened from.

  1. model x_cz_nabidka: name, opportunity, order it was saved from, client, salesperson, with/without
     grant, totals at save time (Celkem s DPH, dotace, konečná cena), a one-line item summary and the
     form state as JSON (technical, only the service reads it)
  2. crm.lead.x_cz_nabidka_ids + access rights (salespeople may rename and delete)
  3. crm.lead form: tab "Nabídky" (only when the opportunity has some): rename inline, delete
No automations, no menu. Undo: archive the view (the model can stay).

    python setup_nabidky.py           # dry run
    python setup_nabidky.py --apply
"""
import os
import sys
import xmlrpc.client

from dotenv import load_dotenv

HERE = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(HERE, '.env'))
load_dotenv(os.path.join(HERE, '..', 'contract_service', '.env'))

URL, DB, USER, KEY = (os.environ[k] for k in ('ODOO_URL', 'ODOO_DB', 'ODOO_USER', 'ODOO_API_KEY'))
uid = xmlrpc.client.ServerProxy(f'{URL}/xmlrpc/2/common').authenticate(DB, USER, KEY, {})
m = xmlrpc.client.ServerProxy(f'{URL}/xmlrpc/2/object')
call = lambda model, method, a, kw=None: m.execute_kw(DB, uid, KEY, model, method, a, kw or {})
apply = '--apply' in sys.argv

N = 'x_cz_nabidka'
VIEW_NAME = 'LUNASTAV: crm.lead form — Nabídky'


def say(msg):
    print(('' if apply else '[dry] ') + msg)


def xmlid(module, name):
    return call('ir.model.data', 'search_read', [[('module', '=', module), ('name', '=', name)]],
                {'fields': ['res_id']})[0]['res_id']


def model_id(name):
    ids = call('ir.model', 'search', [[('model', '=', name)]])
    return ids[0] if ids else None


def ensure_field(model, name, label, ttype, **extra):
    if call('ir.model.fields', 'search', [[('model', '=', model), ('name', '=', name)]]):
        return
    say(f'field {model}.{name} ({ttype}): create')
    if apply:
        call('ir.model.fields', 'create', [{'model_id': model_id(model), 'name': name, 'field_description': label,
                                            'ttype': ttype, 'state': 'manual', **extra}])


def ensure_record(model, domain, vals, label):
    ids = call(model, 'search', [domain], {'context': {'active_test': False}})
    say(f'{label}: {"update id=%d" % ids[0] if ids else "create"}')
    if not apply:
        return ids[0] if ids else None
    if ids:
        call(model, 'write', [ids, vals])
        return ids[0]
    return call(model, 'create', [vals])


# ── 1. model ─────────────────────────────────────────────────────────────────
if model_id(N):
    say(f'model {N}: exists')
else:
    say(f'model {N}: create')
    if apply:
        call('ir.model', 'create', [{
            'name': 'Nabídka – varianta zakázky', 'model': N, 'state': 'manual', 'order': 'id desc',
            'field_id': [(0, 0, {'name': 'x_name', 'field_description': 'Název', 'ttype': 'char',
                                 'state': 'manual', 'required': True})],
        }])

if model_id(N) or not apply:
    ensure_field(N, 'x_lead_id', 'Příležitost', 'many2one', relation='crm.lead', on_delete='cascade', index=True)
    ensure_field(N, 'x_order_id', 'Uloženo z objednávky', 'many2one', relation='sale.order', on_delete='set null')
    ensure_field(N, 'x_partner_id', 'Zákazník', 'many2one', relation='res.partner', on_delete='set null')
    ensure_field(N, 'x_obchodnik_id', 'Obchodník', 'many2one', relation='res.users', on_delete='set null')
    ensure_field(N, 'x_s_dotaci', 'Dotace', 'selection', selection_ids=[
        (0, 0, {'value': 's_dotaci', 'name': 'S dotací', 'sequence': 1}),
        (0, 0, {'value': 'bez_dotace', 'name': 'Bez dotace', 'sequence': 2}),
    ])
    ensure_field(N, 'x_currency_id', 'Měna', 'many2one', relation='res.currency')
    for name, label in [('x_cena_s_dph', 'Celkem s DPH'), ('x_dotace', 'Dotace NZÚ'),
                        ('x_konecna_cena', 'Konečná cena po odečtení dotace')]:
        ensure_field(N, name, label, 'monetary', currency_field='x_currency_id')
    ensure_field(N, 'x_polozky', 'Položky', 'char')
    ensure_field(N, 'x_form_json', 'Stav formuláře (technické)', 'text')
    ensure_field('crm.lead', 'x_cz_nabidka_ids', 'Nabídky', 'one2many', relation=N, relation_field='x_lead_id')

# ── 2. access ────────────────────────────────────────────────────────────────
if model_id(N):
    for g in ('group_sale_salesman', 'group_sale_manager'):
        gid = xmlid('sales_team', g)
        ensure_record('ir.model.access', [('model_id', '=', model_id(N)), ('group_id', '=', gid)],
                      {'name': f'{N} {g}', 'model_id': model_id(N), 'group_id': gid,
                       'perm_read': True, 'perm_create': True, 'perm_write': True, 'perm_unlink': True},
                      f'access {N}/{g}')
else:
    say(f'access {N}/group_sale_salesman + group_sale_manager: create (read/create/write/delete)')

# ── 3. tab on the opportunity ────────────────────────────────────────────────
LEAD_FORM = """<data>
  <xpath expr="//notebook" position="inside">
    <page name="x_cz_nabidky" string="Nabídky" invisible="not x_cz_nabidka_ids">
      <field name="x_cz_nabidka_ids">
        <list editable="bottom" create="0">
          <field name="x_name"/>
          <field name="x_s_dotaci" readonly="1"/>
          <field name="x_polozky" readonly="1"/>
          <field name="x_currency_id" column_invisible="1"/>
          <field name="x_cena_s_dph" readonly="1"/>
          <field name="x_dotace" readonly="1"/>
          <field name="x_konecna_cena" readonly="1"/>
          <field name="x_obchodnik_id" readonly="1" optional="hide" widget="many2one_avatar_user"/>
          <field name="create_date" string="Uloženo" readonly="1"/>
        </list>
      </field>
    </page>
  </xpath>
</data>"""
if model_id(N) or not apply:
    ensure_record('ir.ui.view', [('name', '=', VIEW_NAME)],
                  {'name': VIEW_NAME, 'model': 'crm.lead', 'type': 'form', 'mode': 'extension',
                   'inherit_id': xmlid('crm', 'crm_lead_view_form'), 'priority': 460, 'arch_db': LEAD_FORM},
                  'view crm.lead form Nabídky (new extension view, no existing view is changed)')
