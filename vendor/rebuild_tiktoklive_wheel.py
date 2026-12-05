"""Rebuild the bundled pure-Python wheel from its editable source tree."""
from pathlib import Path
import base64, csv, hashlib, io, zipfile
base = Path(__file__).resolve().parent
source = base / 'tiktoklive-source'
wheel = base / 'tiktoklive-6.6.6-py3-none-any.whl'
record = 'tiktoklive-6.6.6.dist-info/RECORD'
files = {p.relative_to(source).as_posix(): p.read_bytes() for p in source.rglob('*') if p.is_file() and '__pycache__' not in p.parts and p.suffix != '.pyc'}
rows = io.StringIO(newline='')
w = csv.writer(rows, lineterminator='\n')
for name, data in sorted(files.items()):
    w.writerow([name, 'sha256=' + base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode().rstrip('='), len(data)])
w.writerow([record, '', ''])
files[record] = rows.getvalue().encode()
with zipfile.ZipFile(wheel, 'w', compression=zipfile.ZIP_STORED) as z:
    for name, data in sorted(files.items()):
        info = zipfile.ZipInfo(name, (2020, 1, 1, 0, 0, 0))
        info.external_attr = 0o100644 << 16
        z.writestr(info, data)
print(hashlib.sha256(wheel.read_bytes()).hexdigest())
