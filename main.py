"""DeployDash — One-click deploy dashboard for GitHub repos."""
from __future__ import annotations
import json, os, re, shutil, signal, sqlite3, subprocess, time
from pathlib import Path
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel
from typing import Optional

app = FastAPI(title="DeployDash", version="1.0.0")
DB = Path(__file__).parent / "deploydash.db"
APPS_DIR = Path(__file__).parent / "apps"
APPS_DIR.mkdir(exist_ok=True)

def get_db():
    conn = sqlite3.connect(str(DB))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn

def init_db():
    conn = get_db()
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS apps (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            repo_url TEXT,
            local_path TEXT,
            port INTEGER,
            status TEXT DEFAULT 'stopped',
            project_type TEXT DEFAULT '',
            pid INTEGER,
            created_at REAL,
            last_log TEXT DEFAULT ''
        );
    """)
    conn.commit()
    conn.close()

init_db()
_next_port = 9000

def detect_type(path: Path) -> str:
    if (path / "requirements.txt").exists() or (path / "pyproject.toml").exists() or any(path.glob("*.py")):
        return "python"
    if (path / "package.json").exists():
        return "node"
    if (path / "go.mod").exists():
        return "go"
    if (path / "Cargo.toml").exists():
        return "rust"
    return "unknown"

def find_entry(path: Path, ptype: str) -> Optional[str]:
    if ptype == "python":
        for name in ["main.py", "app.py", "server.py", "manage.py", "wsgi.py"]:
            if (path / name).exists():
                return name
        # Check pyproject.toml for scripts
        pt = path / "pyproject.toml"
        if pt.exists():
            content = pt.read_text()
            m = re.search(r'build-backend\s*=\s*"([^"]+)"', content)
            if m: return "pyproject"
        return None
    if ptype == "node":
        pkg = json.loads((path / "package.json").read_text())
        scripts = pkg.get("scripts", {})
        return scripts.get("start") or scripts.get("dev")
    return None

@app.get("/api/apps")
def list_apps():
    conn = get_db()
    apps = [dict(r) for r in conn.execute("SELECT * FROM apps ORDER BY created_at DESC").fetchall()]
    conn.close()
    # Check if still running
    for a in apps:
        if a["status"] == "running" and a["pid"]:
            try:
                os.kill(a["pid"], 0)
            except OSError:
                a["status"] = "stopped"
                conn2 = get_db()
                conn2.execute("UPDATE apps SET status='stopped' WHERE id=?", (a["id"],))
                conn2.commit()
                conn2.close()
    return apps

class DeployIn(BaseModel):
    repo_url: str
    name: str = ""

@app.post("/api/deploy")
def deploy(body: DeployIn):
    global _next_port
    conn = get_db()

    # Find next available port
    existing = [r["port"] for r in conn.execute("SELECT port FROM apps").fetchall()]
    port = 9000
    while port in existing:
        port += 1

    name = body.name or body.repo_url.split("/")[-1].replace(".git", "")
    app_dir = APPS_DIR / name

    # Clone
    if app_dir.exists():
        shutil.rmtree(app_dir)

    result = subprocess.run(["git", "clone", "--depth=1", body.repo_url, str(app_dir)], capture_output=True, text=True, timeout=60)
    if result.returncode != 0:
        conn.close()
        raise HTTPException(400, f"Clone failed: {result.stderr[:200]}")

    ptype = detect_type(app_dir)
    entry = find_entry(app_dir, ptype)

    # Install deps
    log = f"Cloned to {app_dir}\nType: {ptype}\nEntry: {entry}\n"
    if ptype == "python":
        r = subprocess.run(["pip", "install", "-r", "requirements.txt"], cwd=str(app_dir), capture_output=True, text=True, timeout=120)
        log += f"pip install: {'ok' if r.returncode==0 else r.stderr[:100]}\n"
    elif ptype == "node":
        r = subprocess.run(["npm", "install"], cwd=str(app_dir), capture_output=True, text=True, timeout=120)
        log += f"npm install: {'ok' if r.returncode==0 else r.stderr[:100]}\n"

    conn.execute(
        "INSERT INTO apps (name,repo_url,local_path,port,status,project_type,created_at,last_log) VALUES (?,?,?,?,?,?,?,?)",
        (name, body.repo_url, str(app_dir), port, "installed", ptype, time.time(), log)
    )
    conn.commit()
    app_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    conn.close()
    return {"id": app_id, "port": port, "type": ptype, "log": log}

@app.post("/api/apps/{aid}/start")
def start_app(aid: int):
    conn = get_db()
    r = conn.execute("SELECT * FROM apps WHERE id=?", (aid,)).fetchone()
    if not r: conn.close(); raise HTTPException(404, "Not found")
    app_info = dict(r)

    app_dir = Path(app_info["local_path"])
    port = app_info["port"]
    ptype = app_info["project_type"]
    entry = find_entry(app_dir, ptype)

    cmd = None
    if ptype == "python" and entry:
        cmd = f"cd {app_dir} && python3 {entry}"
        if "uvicorn" in (app_dir / entry).read_text()[:500] if (app_dir / entry).exists() else False:
            cmd = f"cd {app_dir} && python3 -m uvicorn {entry.replace('.py','')}:app --host 0.0.0.0 --port {port}"
        else:
            cmd = f"cd {app_dir} && python3 {entry}"
    elif ptype == "node":
        cmd = f"cd {app_dir} && npm start"
    else:
        conn.close(); raise HTTPException(400, f"Cannot auto-start {ptype} project")

    proc = subprocess.Popen(cmd, shell=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, preexec_fn=os.setsid)
    time.sleep(2)

    conn.execute("UPDATE apps SET status='running',pid=? WHERE id=?", (proc.pid, aid))
    conn.commit()
    conn.close()
    return {"pid": proc.pid, "port": port, "status": "running"}

@app.post("/api/apps/{aid}/stop")
def stop_app(aid: int):
    conn = get_db()
    r = conn.execute("SELECT pid FROM apps WHERE id=?", (aid,)).fetchone()
    if not r or not r["pid"]: conn.close(); raise HTTPException(404, "Not found")
    try:
        os.killpg(os.getpgid(r["pid"]), signal.SIGTERM)
    except OSError: pass
    conn.execute("UPDATE apps SET status='stopped',pid=NULL WHERE id=?", (aid,))
    conn.commit()
    conn.close()
    return {"ok": True}

@app.delete("/api/apps/{aid}")
def delete_app(aid: int):
    conn = get_db()
    r = conn.execute("SELECT * FROM apps WHERE id=?", (aid,)).fetchone()
    if not r: conn.close(); raise HTTPException(404, "Not found")
    # Stop if running
    if r["pid"]:
        try: os.killpg(os.getpgid(r["pid"]), signal.SIGTERM)
        except: pass
    # Remove files
    local = r["local_path"]
    if local and Path(local).exists():
        shutil.rmtree(local, ignore_errors=True)
    conn.execute("DELETE FROM apps WHERE id=?", (aid,))
    conn.commit()
    conn.close()
    return {"ok": True}

@app.get("/api/apps/{aid}/logs")
def get_logs(aid: int):
    conn = get_db()
    r = conn.execute("SELECT local_path FROM apps WHERE id=?", (aid,)).fetchone()
    conn.close()
    if not r: raise HTTPException(404, "Not found")
    # Try reading common log files
    logs = ""
    for name in ["app.log", "output.log", "server.log"]:
        p = Path(r["local_path"]) / name
        if p.exists():
            logs = p.read_text()[-5000:]  # last 5KB
            break
    return {"logs": logs}

@app.get("/health")
def health(): return {"status": "ok"}

@app.get("/", response_class=HTMLResponse)
def index(): return HTML

HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>DeployDash</title>
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'%3E%3Cdefs%3E%3ClinearGradient id='g' x1='0' y1='0' x2='1' y2='1'%3E%3Cstop offset='0' stop-color='%233b82f6'/%3E%3Cstop offset='1' stop-color='%238b5cf6'/%3E%3C/linearGradient%3E%3C/defs%3E%3Cpath d='M16 3s-9 7-9 15c0 2.5 1.3 4.5 3 5.8L8.5 28l4.5-2.5c1 .4 2 .6 3 .6s2-.2 3-.6L23.5 28l-1.5-4.2c1.7-1.3 3-3.3 3-5.8 0-8-9-15-9-15z' fill='url(%23g)'/%3E%3Ccircle cx='16' cy='14' r='3' fill='white' fill-opacity='.85'/%3E%3Cpath d='M14 24c.5 1.5 1 3 2 4 1-1 1.5-2.5 2-4 0 0-1 .5-2 .5s-2-.5-2-.5z' fill='%23f59e0b' fill-opacity='.8'/%3E%3C/svg%3E">
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=JetBrains+Mono:wght@400;500&display=swap" rel="stylesheet">
<style>
*{margin:0;padding:0;box-sizing:border-box}
:root{--bg:#0c1222;--surface:#141b2d;--card:#1a2236;--border:#1e293b;--text:#e2e8f0;--muted:#64748b;--accent:#3b82f6;--accent2:#8b5cf6;--green:#10b981;--red:#ef4444;--orange:#f59e0b;--grad:linear-gradient(135deg,#3b82f6,#8b5cf6)}
body{background:var(--bg);color:var(--text);font-family:'Inter',sans-serif;min-height:100vh}
.container{max-width:1000px;margin:0 auto;padding:0 1.5rem}
.nav{background:var(--surface);border-bottom:1px solid var(--border);padding:1rem 0;position:sticky;top:0;z-index:100}
.nav-inner{display:flex;align-items:center;justify-content:space-between}
.logo{display:flex;align-items:center;gap:.6rem;font-size:1.3rem;font-weight:700}
.logo-icon{width:32px;height:32px;background:var(--grad);border-radius:8px;display:flex;align-items:center;justify-content:center;color:#fff;transition:transform .2s,box-shadow .2s}
.logo:hover .logo-icon{transform:scale(1.1) rotate(-5deg);box-shadow:0 0 16px rgba(59,130,246,.4)}
.logo span{background:var(--grad);-webkit-background-clip:text;-webkit-text-fill-color:transparent}
.btn{background:var(--grad);color:#fff;border:none;border-radius:8px;padding:.55rem 1.2rem;font-size:.85rem;font-weight:600;cursor:pointer;transition:transform .15s}
.btn:hover{transform:translateY(-1px)}
.btn-ghost{background:var(--card);border:1px solid var(--border);color:var(--muted);border-radius:8px;padding:.45rem .9rem;font-size:.8rem;cursor:pointer;transition:all .2s}
.btn-ghost:hover{border-color:var(--accent);color:var(--text)}
.btn-green{background:rgba(16,185,129,.15);color:var(--green);border:1px solid rgba(16,185,129,.2)}
.btn-green:hover{background:rgba(16,185,129,.25)}
.btn-red{background:rgba(239,68,68,.15);color:var(--red);border:1px solid rgba(239,68,68,.2)}
.btn-red:hover{background:rgba(239,68,68,.25)}
.main{padding:2rem 0}
h1{font-size:1.5rem;margin-bottom:.5rem}
.subtitle{color:var(--muted);font-size:.9rem;margin-bottom:1.5rem}

.stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:1rem;margin-bottom:2rem}
.stat{background:var(--card);border:1px solid var(--border);border-radius:12px;padding:1rem;text-align:center}
.stat-val{font-size:1.6rem;font-weight:700;background:var(--grad);-webkit-background-clip:text;-webkit-text-fill-color:transparent}
.stat-label{color:var(--muted);font-size:.7rem;text-transform:uppercase;margin-top:.2rem}

/* Deploy form */
.deploy-form{background:var(--card);border:1px solid var(--border);border-radius:12px;padding:1.25rem;margin-bottom:2rem;display:flex;gap:.75rem;align-items:flex-end;flex-wrap:wrap}
.deploy-form .form-group{flex:1;min-width:200px}
.deploy-form label{display:block;color:var(--muted);font-size:.8rem;margin-bottom:.35rem}
.deploy-form input{width:100%;background:var(--bg);border:1px solid var(--border);border-radius:8px;padding:.55rem .8rem;color:var(--text);font-size:.9rem;outline:none;font-family:'JetBrains Mono',monospace}
.deploy-form input:focus{border-color:var(--accent)}

/* App cards */
.app-card{background:var(--card);border:1px solid var(--border);border-radius:12px;padding:1.25rem;margin-bottom:1rem;transition:border-color .2s}
.app-card:hover{border-color:var(--accent)}
.app-header{display:flex;align-items:center;justify-content:space-between;gap:1rem;flex-wrap:wrap}
.app-name{font-size:1.1rem;font-weight:600;display:flex;align-items:center;gap:.5rem}
.app-meta{display:flex;gap:.75rem;flex-wrap:wrap;margin-top:.5rem;color:var(--muted);font-size:.8rem}
.app-meta span{display:flex;align-items:center;gap:.3rem}
.app-actions{display:flex;gap:.4rem}
.status-dot{width:8px;height:8px;border-radius:50%;display:inline-block}
.status-running{background:var(--green)}
.status-stopped{background:var(--red)}
.status-installed{background:var(--orange)}
.badge{display:inline-flex;padding:.15rem .5rem;border-radius:4px;font-size:.7rem;font-weight:500}
.badge-green{background:rgba(16,185,129,.12);color:var(--green);border:1px solid rgba(16,185,129,.2)}
.badge-red{background:rgba(239,68,68,.12);color:var(--red);border:1px solid rgba(239,68,68,.2)}
.badge-orange{background:rgba(245,158,11,.12);color:var(--orange);border:1px solid rgba(245,158,11,.2)}
.badge-blue{background:rgba(59,130,246,.12);color:var(--accent);border:1px solid rgba(59,130,246,.2)}

.log-box{margin-top:.75rem;background:var(--bg);border:1px solid var(--border);border-radius:8px;padding:.75rem;font-family:'JetBrains Mono',monospace;font-size:.75rem;max-height:200px;overflow-y:auto;white-space:pre-wrap;color:var(--muted)}

.empty{text-align:center;padding:3rem;color:var(--muted)}
.fade-in{animation:fadeIn .3s ease-out}
@keyframes fadeIn{from{opacity:0;transform:translateY(8px)}to{opacity:1;transform:translateY(0)}}
</style>
</head>
<body>
<nav class="nav"><div class="container nav-inner">
  <div class="logo"><div class="logo-icon"><svg width="18" height="18" viewBox="0 0 32 32" fill="none" xmlns="http://www.w3.org/2000/svg"><path d="M16 3s-9 7-9 15c0 2.5 1.3 4.5 3 5.8L8.5 28l4.5-2.5c1 .4 2 .6 3 .6s2-.2 3-.6L23.5 28l-1.5-4.2c1.7-1.3 3-3.3 3-5.8 0-8-9-15-9-15z" fill="white"/><circle cx="16" cy="14" r="3" fill="#3b82f6" fill-opacity="0.3"/><path d="M14 24c.5 1.5 1 3 2 4 1-1 1.5-2.5 2-4 0 0-1 .5-2 .5s-2-.5-2-.5z" fill="white" fill-opacity="0.5"/></svg></div><span>DeployDash</span></div>
</div></nav>
<div class="container main">
  <h1>Deploy Dashboard</h1>
  <div class="subtitle">One-click deploy from GitHub repos</div>
  <div class="deploy-form fade-in">
    <div class="form-group"><label>GitHub Repo URL *</label><input id="repoUrl" placeholder="https://github.com/user/repo"></div>
    <div class="form-group" style="max-width:180px"><label>Name (optional)</label><input id="appName" placeholder="auto-detect"></div>
    <button class="btn" onclick="deployRepo()"><svg width="16" height="16" viewBox="0 0 32 32" fill="none" xmlns="http://www.w3.org/2000/svg" style="vertical-align:-2px;margin-right:4px"><path d="M16 3s-9 7-9 15c0 2.5 1.3 4.5 3 5.8L8.5 28l4.5-2.5c1 .4 2 .6 3 .6s2-.2 3-.6L23.5 28l-1.5-4.2c1.7-1.3 3-3.3 3-5.8 0-8-9-15-9-15z" fill="white"/><circle cx="16" cy="14" r="3" fill="rgba(255,255,255,0.3)"/><path d="M14 24c.5 1.5 1 3 2 4 1-1 1.5-2.5 2-4 0 0-1 .5-2 .5s-2-.5-2-.5z" fill="white" fill-opacity="0.5"/></svg> Deploy</button>
  </div>
  <div class="stats fade-in" id="statsRow"></div>
  <div id="appsEl"></div>
</div>
<script>
function api(u,o){return fetch(u,o).then(r=>r.json())}
function esc(s){if(!s)return'';const e=document.createElement('span');e.textContent=s;return e.innerHTML}

function statusBadge(s){
  const cls=s==='running'?'badge-green':s==='installed'?'badge-orange':'badge-red';
  return`<span class="badge ${cls}">${s}</span>`;
}

async function load(){
  const apps=await api('/api/apps');
  const running=apps.filter(a=>a.status==='running').length;
  document.getElementById('statsRow').innerHTML=`
    <div class="stat"><div class="stat-val">${apps.length}</div><div class="stat-label">Total Apps</div></div>
    <div class="stat"><div class="stat-val">${running}</div><div class="stat-label">Running</div></div>
    <div class="stat"><div class="stat-val">${apps.length-running}</div><div class="stat-label">Stopped</div></div>`;

  if(!apps.length){document.getElementById('appsEl').innerHTML='<div class="empty"><svg width="24" height="24" viewBox="0 0 32 32" fill="none" xmlns="http://www.w3.org/2000/svg" style="vertical-align:-4px;margin-right:6px"><defs><linearGradient id="esG" x1="0%" y1="0%" x2="100%" y2="100%"><stop offset="0%" stop-color="#3b82f6"/><stop offset="100%" stop-color="#8b5cf6"/></linearGradient></defs><path d="M16 3s-9 7-9 15c0 2.5 1.3 4.5 3 5.8L8.5 28l4.5-2.5c1 .4 2 .6 3 .6s2-.2 3-.6L23.5 28l-1.5-4.2c1.7-1.3 3-3.3 3-5.8 0-8-9-15-9-15z" fill="url(#esG)"/><circle cx="16" cy="14" r="3" fill="white" fill-opacity="0.85"/><path d="M14 24c.5 1.5 1 3 2 4 1-1 1.5-2.5 2-4 0 0-1 .5-2 .5s-2-.5-2-.5z" fill="#f59e0b" fill-opacity="0.8"/></svg> No apps deployed yet. Paste a GitHub URL above to get started!</div>';return}

  document.getElementById('appsEl').innerHTML=apps.map(a=>`
    <div class="app-card fade-in">
      <div class="app-header">
        <div class="app-name"><span class="status-dot status-${a.status}"></span>${esc(a.name)}</div>
        <div class="app-actions">
          ${a.status==='running'
            ?`<button class="btn-ghost btn-red" onclick="stopApp(${a.id})">⏹ Stop</button>`
            :`<button class="btn-ghost btn-green" onclick="startApp(${a.id})">▶ Start</button>`}
          <button class="btn-ghost" onclick="showLogs(${a.id})">📝 Logs</button>
          <button class="btn-ghost btn-red" onclick="deleteApp(${a.id})">🗑️</button>
        </div>
      </div>
      <div class="app-meta">
        <span>${statusBadge(a.status)}</span>
        <span class="badge badge-blue">${a.project_type}</span>
        <span>🔌 Port ${a.port}</span>
        ${a.repo_url?`<a href="${a.repo_url}" target="_blank" style="color:var(--accent)">↗ GitHub</a>`:''}
      </div>
      <div id="logs-${a.id}"></div>
    </div>
  `).join('');
}

async function deployRepo(){
  const url=document.getElementById('repoUrl').value.trim();
  if(!url){alert('Enter a GitHub repo URL');return}
  const name=document.getElementById('appName').value.trim();
  document.getElementById('appsEl').innerHTML='<div class="empty">⏳ Cloning and installing...</div>';
  try{
    await api('/api/deploy',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({repo_url:url,name})});
    document.getElementById('repoUrl').value='';
    document.getElementById('appName').value='';
    load();
  }catch(e){alert('Deploy failed: '+e.message);load()}
}

async function startApp(id){
  document.getElementById('appsEl').innerHTML='<div class="empty">⏳ Starting...</div>';
  await api(`/api/apps/${id}/start`,{method:'POST'});
  load();
}

async function stopApp(id){
  await api(`/api/apps/${id}/stop`,{method:'POST'});
  load();
}

async function deleteApp(id){
  if(!confirm('Delete this app and all its files?'))return;
  await api(`/api/apps/${id}`,{method:'DELETE'});
  load();
}

async function showLogs(id){
  const el=document.getElementById('logs-'+id);
  if(el.innerHTML){el.innerHTML='';return}
  const data=await api(`/api/apps/${id}/logs`);
  el.innerHTML=`<div class="log-box">${esc(data.logs||'No logs available')}</div>`;
}

load();
</script>
</body>
</html>"""

if __name__=="__main__":
    import uvicorn
    uvicorn.run(app,host="0.0.0.0",port=8015)
