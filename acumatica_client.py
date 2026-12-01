"""Read-only live feed of Stock Items -> {SKU: Fragrance} from Acumatica (contract-based REST API).

Env vars (set on Render, never in code):
  ACU_BASE_URL       https://<company>.acumatica.com
  ACU_TENANT         tenant/company login name (appended to the username as user@tenant)
  ACU_CLIENT_ID      Connected App client id (usually already includes @tenant)
  ACU_CLIENT_SECRET  Connected App secret
  ACU_USERNAME / ACU_PASSWORD   a READ-ONLY service user (Stock Items view only)
  ACU_API_VERSION    default 20.200.001
  ACU_FRAGRANCE_ATTR attribute id/name to read, default 'FRAGRANCE'
Only GET requests to the stock item entity are made, paginated, throttled, cached to disk.
If Acumatica is unreachable the last cached copy is used and the report says so."""
import json
import os
import time

import requests

PAGE = 250
PAUSE = 0.3
RETRY = (429, 502, 503, 504)


def _v(x):
    return x.get('value') if isinstance(x, dict) else x


class AcumaticaScents:
    def __init__(self, cache_dir):
        self.base = (os.environ.get('ACU_BASE_URL') or '').rstrip('/')
        self.tenant = os.environ.get('ACU_TENANT', '')
        self.cid = os.environ.get('ACU_CLIENT_ID', '')
        self.secret = os.environ.get('ACU_CLIENT_SECRET', '')
        self.user = os.environ.get('ACU_USERNAME', '')
        self.pw = os.environ.get('ACU_PASSWORD', '')
        self.ver = os.environ.get('ACU_API_VERSION', '20.200.001')
        self.attr = os.environ.get('ACU_FRAGRANCE_ATTR', 'FRAGRANCE').strip().upper()
        self.cache = os.path.join(cache_dir, 'acumatica_fragrance.json')
        self.status = 'not configured'     # shown on the job report
        self.map = {}

    def configured(self):
        return all([self.base, self.cid, self.secret, self.user, self.pw])

    def _token(self):
        user = self.user if '@' in self.user or not self.tenant else '%s@%s' % (self.user, self.tenant)
        r = requests.post(self.base + '/identity/connect/token', timeout=60, data=dict(
            grant_type='password', client_id=self.cid, client_secret=self.secret,
            username=user, password=self.pw, scope='api'))
        r.raise_for_status()
        return r.json()['access_token']

    def _fragrance(self, item):
        """Fragrance from the item's Attributes list (matches attribute id OR description), else a custom field."""
        for a in item.get('Attributes') or []:
            name = str(_v(a.get('AttributeID')) or '').strip().upper()
            desc = str(_v(a.get('AttributeDescription')) or '').strip().upper()
            if self.attr in (name, desc):
                return str(_v(a.get('Value')) or '').strip()
        cf = (item.get('custom') or {})
        for grp in cf.values():
            for k, v in (grp or {}).items():
                if k.strip().upper() == self.attr:
                    return str(_v(v) or '').strip()
        return ''

    def refresh(self):
        """Pull all stock items (read-only, paged). Returns {SKU: fragrance}; falls back to the cache on any failure."""
        if not self.configured():
            self.status = 'not configured'
            return self._load_cache()
        try:
            tok = self._token()
            hdr = {'Authorization': 'Bearer ' + tok, 'Accept': 'application/json'}
            url = '%s/entity/Default/%s/StockItem' % (self.base, self.ver)
            out, skip, n_items = {}, 0, 0
            while True:
                params = {'$top': PAGE, '$skip': skip, '$select': 'InventoryID,ItemStatus', '$expand': 'Attributes'}
                for attempt in range(4):
                    r = requests.get(url, params=params, headers=hdr, timeout=300)
                    if r.status_code in RETRY:
                        time.sleep(float(r.headers.get('Retry-After') or 2 ** (attempt + 1)))
                        continue
                    r.raise_for_status()
                    break
                rows = r.json()
                for it in rows:
                    sku = str(_v(it.get('InventoryID')) or '').strip().upper()
                    if sku:
                        n_items += 1
                        out[sku] = self._fragrance(it)
                if len(rows) < PAGE:
                    break
                skip += PAGE
                time.sleep(PAUSE)
            self.map = out
            self._save_cache(out)
            filled = sum(1 for v in out.values() if v)
            self.status = 'live: %d stock items, %d with a Fragrance' % (n_items, filled)
            return out
        except Exception as e:     # never fail the run because Acumatica is down
            self.status = 'Acumatica unavailable (%s); using last cached copy' % type(e).__name__
            return self._load_cache()

    def _save_cache(self, m):
        tmp = self.cache + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump({'pulled': time.time(), 'items': m}, f)
        os.replace(tmp, self.cache)

    def _load_cache(self):
        try:
            with open(self.cache, encoding='utf-8') as f:
                d = json.load(f)
            self.map = d.get('items', {})
            age = (time.time() - d.get('pulled', 0)) / 3600
            if self.status in ('not configured',) or self.status.startswith('Acumatica unavailable'):
                self.status += ' (cache %.0fh old)' % age
        except (OSError, ValueError):
            self.map = {}
        return self.map
