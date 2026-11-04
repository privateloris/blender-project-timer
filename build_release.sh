#!/bin/sh
# Builds dist/<zip> from tracked files and writes manifest.json (run in repo root, after commit).
set -e
cd "$(dirname "$0")"
VER=$(python3 -c "import ast,re;s=open('__init__.py').read();print('.'.join(re.search(r'\"version\": \((\d+), (\d+), (\d+)\)',s).groups()))")
ZIP=project_timer-$VER.zip
mkdir -p dist; rm -f dist/$ZIP
git archive --format=zip --prefix=project_timer/ -o dist/$ZIP HEAD __init__.py updater.py LICENSE
python3 - "$VER" "$ZIP" <<'PY2'
import sys,hashlib,json,datetime
ver,z=sys.argv[1:3]; data=open('dist/'+z,'rb').read()
t=[int(x) for x in ver.split('.')]
json.dump({"id":"timer","version":ver,"version_tuple":t,
 "released":datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
 "download_url":"https://github.com/privateloris/blender-project-timer/releases/download/v"+ver+"/"+z,
 "changelog":"","blender_min":"4.0.0","size_bytes":len(data),
 "sha256":hashlib.sha256(data).hexdigest()},open('manifest.json','w'),indent=2)
open('manifest.json','a').write('\n')
PY2
