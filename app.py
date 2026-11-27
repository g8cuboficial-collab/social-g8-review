import re, mimetypes
from urllib.parse import quote, urlencode
import os, sqlite3, json, threading, time, uuid, hmac, secrets
from datetime import datetime, timezone
from flask import Flask, request, jsonify, send_from_directory, abort, session, redirect
import requests
from pathlib import Path
from urllib.parse import urlsplit
from flask import send_file
ROOT=Path(__file__).resolve().parent
os.chdir(ROOT)
UPLOAD=ROOT / "uploads"
UPLOAD.mkdir(exist_ok=True)
from dotenv import load_dotenv
# Review deployment is deliberately isolated from production.
load_dotenv(override=False)
if not os.getenv('ADMIN_PASSWORD') or not os.getenv('SESSION_SECRET'):
 raise RuntimeError('Configure ADMIN_PASSWORD e SESSION_SECRET no Render')
if os.getenv('LIVE_PUBLISH','0') != '0' or json.loads(os.getenv('META_ACCOUNTS','{}')) != {}:
 raise RuntimeError('Ambiente preliminar: publicacao real e contas reais desativadas')
if os.getenv('SUPABASE_SECRET_KEY'):
 raise RuntimeError('Nao use credenciais do Supabase de producao')
app=Flask(__name__); app.secret_key=os.getenv('SESSION_SECRET') or secrets.token_hex(32)
app.config.update(MAX_CONTENT_LENGTH=20*1024*1024, SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE='Lax', SESSION_COOKIE_SECURE=True)
CONNECTED={}; PENDING={}; DB='review.db'; LOCK=threading.Lock(); LOGIN_LOCK=threading.Lock(); LOGIN_ATTEMPTS=[]
def db():
 c=sqlite3.connect(DB,timeout=15); c.row_factory=sqlite3.Row; return c
with db() as c:
 c.executescript('CREATE TABLE IF NOT EXISTS clients(id TEXT PRIMARY KEY,name TEXT NOT NULL); CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY,client TEXT,network TEXT,kind TEXT,media TEXT,caption TEXT,due TEXT,status TEXT,error TEXT,remote TEXT);')
 for col,typ in [('color',"TEXT DEFAULT '#4269bd'"),('logo',"TEXT DEFAULT ''")]:
  if col not in [r[1] for r in c.execute('PRAGMA table_info(clients)')]: c.execute(f'ALTER TABLE clients ADD COLUMN {col} {typ}')
 if 'real' not in [r[1] for r in c.execute('PRAGMA table_info(jobs)')]: c.execute('ALTER TABLE jobs ADD COLUMN real INTEGER NOT NULL DEFAULT 0')
 # Interrupted publishing must not be retried automatically: it might already be live.
 c.execute("UPDATE jobs SET status='revisar',error='Execução interrompida; confira a rede antes de reenviar' WHERE status='enviando'")
@app.before_request
def auth():
 if request.path in ('/','/login'): return
 if not session.get('ok'): abort(401)
 if request.method!='GET' and request.headers.get('X-CSRF')!=session.get('csrf'): abort(403)
@app.after_request
def security_headers(response):
 response.headers['Cache-Control']='no-store'
 response.headers['Referrer-Policy']='no-referrer'
 response.headers['X-Content-Type-Options']='nosniff'
 response.headers['X-Frame-Options']='DENY'
 return response
@app.get('/')
def index(): return send_from_directory('.', 'index.html')
@app.post('/login')
def login():
 with LOGIN_LOCK:
  now=time.monotonic(); LOGIN_ATTEMPTS[:]=[t for t in LOGIN_ATTEMPTS if now-t<60]
  if len(LOGIN_ATTEMPTS)>=20: return jsonify(error='Limite de tentativas; tente novamente em um minuto'),429
  LOGIN_ATTEMPTS.append(now)
 password=os.getenv('ADMIN_PASSWORD','')
 if not password or not hmac.compare_digest(str(request.json.get('password','')),password): return jsonify(error='Senha inválida ou não configurada'),401
 session['ok']=True; session['csrf']=secrets.token_hex(24); return jsonify(csrf=session['csrf'])
@app.get('/api/data')
def data():
 with db() as c: return jsonify(clients=[dict(r) for r in c.execute('SELECT * FROM clients ORDER BY name')],jobs=[dict(r) for r in c.execute('SELECT * FROM jobs ORDER BY due')],live=os.getenv('LIVE_PUBLISH')=='1',connections={k:bool(v.get('ig_id') and v.get('token')) for k,v in accounts().items()})
@app.post('/api/clients')
def client():
 name=str(request.json.get('name','')).strip()
 if not name or len(name)>100: abort(400)
 with db() as c: c.execute('INSERT INTO clients(id,name) VALUES(?,?)',(uuid.uuid4().hex[:12],name))
 return jsonify(ok=True)
@app.post('/api/jobs')
def jobs():
 rows=request.json.get('jobs',[])
 if not isinstance(rows,list) or not 1<=len(rows)<=100: abort(400)
 prepared=[]
 with db() as c:
  ids={r[0] for r in c.execute('SELECT id FROM clients')}
  for j in rows:
   if j['client'] not in ids or j['network'] not in ('Instagram','Facebook') or j['kind'] not in ('image','reel','carousel'): abort(400)
   media=j['media']; kind=j['kind']
   if not isinstance(media,list) or not all(valid_media(u) for u in media) or (kind=='carousel' and not 2<=len(media)<=10) or (kind!='carousel' and len(media)!=1) or (j['network']=='Facebook' and kind!='image'): abort(400)
   dt=datetime.fromisoformat(j['due']);
   if dt.tzinfo is None or dt<=datetime.now(timezone.utc): abort(400)
   real=j.get('real') is True
   if real and (os.getenv('LIVE_PUBLISH')!='1' or j['network']!='Instagram' or not accounts().get(j['client'],{}).get('token') or not accounts().get(j['client'],{}).get('ig_id')): return jsonify(error='Publicação real indisponível para esta conta.'),400
   prepared.append((uuid.uuid4().hex,j['client'],j['network'],kind,json.dumps(media),str(j['caption']),dt.astimezone(timezone.utc).isoformat(),'agendado','','',int(real)))
  c.executemany('INSERT INTO jobs(id,client,network,kind,media,caption,due,status,error,remote,real) VALUES(?,?,?,?,?,?,?,?,?,?,?)',prepared)
 return jsonify(ok=True)
@app.post('/api/cancel/<id>')
def cancel(id):
 with db() as c: c.execute("UPDATE jobs SET status='cancelado' WHERE id=? AND status='agendado'",(id,))
 return jsonify(ok=True)
def valid_media(u):
 if not isinstance(u,str): return False
 if u.startswith('/api/media/'):
  name=u.split('/')[-1]
  return bool(name) and (UPLOAD/name).is_file() and '/' not in name and '\\' not in name
 return False  # No external URLs in preliminary review environment.
@app.post('/api/upload')
def upload():
 files=request.files.getlist('files'); saved=[]
 if sum(f.stat().st_size for f in UPLOAD.iterdir() if f.is_file())>100_000_000: abort(413)
 if not 1<=len(files)<=10: abort(400)
 for f in files:
  ext=Path(f.filename or '').suffix.lower()
  if ext not in ('.jpg','.jpeg','.png','.webp','.mp4','.mov'): abort(400)
  name=uuid.uuid4().hex+ext; f.save(UPLOAD/name); saved.append('/api/media/'+name)
 return jsonify(media=saved)
@app.get('/api/media/<name>')
def media_file(name):
 return send_from_directory(UPLOAD,name)
@app.post('/api/client/<id>')
def update_client(id):
 import re
 p=request.json; color=p.get('color',''); logo=p.get('logo',''); name=str(p.get('name','')).strip()
 if not name or len(name)>100 or not re.fullmatch(r'#[0-9a-fA-F]{6}',color) or (logo and not valid_media(logo)): abort(400)
 with db() as c: c.execute('UPDATE clients SET name=?,color=?,logo=? WHERE id=?',(name,color,logo,id))
 return jsonify(ok=True)
@app.post('/api/edit/<id>')
def edit(id):
 p=request.json
 try: dt=datetime.fromisoformat(p['due']); assert dt.tzinfo and dt>datetime.now(timezone.utc)
 except (ValueError,TypeError,KeyError,AssertionError): abort(400)
 with db() as c:
  r=c.execute("UPDATE jobs SET due=?,caption=? WHERE id=? AND status='agendado'",(dt.astimezone(timezone.utc).isoformat(),str(p.get('caption','')),id))
  if not r.rowcount: abort(409)
 return jsonify(ok=True)
def graph(method,path,token,params=None):
 version=os.environ['META_GRAPH_VERSION']; url=f'https://graph.facebook.com/{version}/{path}'
 p=dict(params or {})
 r=requests.request(method,url,params=p if method=='GET' else None,data=p if method=='POST' else None,headers={'Authorization':'Bearer '+token},timeout=45)
 if not r.ok: raise RuntimeError('Meta HTTP '+str(r.status_code)+': '+str(r.json().get('error',{}).get('code','?')))
 return r.json()
def ready(cid,token):
 for _ in range(30):
  s=graph('GET',cid,token,{'fields':'status_code'}).get('status_code')
  if s=='FINISHED': return
  if s in ('ERROR','EXPIRED'): raise RuntimeError('Contêiner '+s)
  time.sleep(10)
 raise RuntimeError('Mídia não ficou pronta no prazo')
def accounts():
 try:
  return dict(CONNECTED)
 except (ValueError,AttributeError): return {}

@app.get('/api/session')
def resume_session():
 return jsonify(csrf=session['csrf'], notice=session.pop('meta_notice',''))

def meta_config():
 return {k:os.environ['META_'+k] for k in ('APP_ID','APP_SECRET','CONFIG_ID','REDIRECT_URI','GRAPH_VERSION')}

@app.post('/api/meta/start/<client_id>')
def meta_start(client_id):
 with db() as c:
  if not c.execute('SELECT 1 FROM clients WHERE id=?',(client_id,)).fetchone(): abort(404)
 try: cfg=meta_config()
 except KeyError: return jsonify(error='Configuração Meta incompleta'),400
 state=secrets.token_urlsafe(32)
 session['oauth']={'state':state,'client':client_id,'expires':time.time()+600}
 url='https://www.facebook.com/'+cfg['GRAPH_VERSION']+'/dialog/oauth?'+urlencode({'client_id':cfg['APP_ID'],'config_id':cfg['CONFIG_ID'],'redirect_uri':cfg['REDIRECT_URI'],'response_type':'code','override_default_response_type':'true','state':state})
 return jsonify(url=url)

@app.get('/auth/meta/callback')
def meta_callback():
 pending=session.pop('oauth',{})
 def finish(message):
  session['meta_notice']=message
  return redirect('/?meta=1',303)
 if not pending or pending['expires']<time.time() or not hmac.compare_digest(pending['state'],request.args.get('state','')): return finish('Autorização expirada ou inválida. Tente novamente.')
 if not request.args.get('code'): return finish('Autorização cancelada ou não concedida.')
 try:
  cfg=meta_config(); base='https://graph.facebook.com/'+cfg['GRAPH_VERSION']+'/'
  r=requests.get(base+'oauth/access_token',params={'client_id':cfg['APP_ID'],'client_secret':cfg['APP_SECRET'],'redirect_uri':cfg['REDIRECT_URI'],'code':request.args['code']},timeout=30)
  r.raise_for_status(); token=r.json()['access_token']
  debug=graph('GET','debug_token',cfg['APP_ID']+'|'+cfg['APP_SECRET'],{'input_token':token})['data']
  if not debug.get('is_valid') or str(debug.get('app_id'))!=cfg['APP_ID']: return finish('Token não validado pela Meta.')
  found={}; diagnostics=[]
  def discover(path,fields,token_used):
   try:
    result=graph('GET',path,token_used,{'fields':fields,'limit':100})
    rows=result.get('data',[])
    diagnostics.append(path+': '+str(len(rows)))
    return rows
   except Exception as exc:
    diagnostics.append(path+': '+(str(exc) if isinstance(exc,RuntimeError) and re.fullmatch(r'Meta HTTP \d+: [0-9?]+',str(exc)) else 'falha'))
    return []
  def add_profile(target,token_used):
   if not str(target).isdigit(): return
   try:
    profile=graph('GET',str(target),token_used,{'fields':'id,username'})
    if profile.get('username') and str(profile.get('id','')).isdigit():
     found[str(profile['id'])]={'ig_id':str(profile['id']),'username':profile['username'],'token':token_used}
   except Exception as exc:
    diagnostics.append('perfil: '+(str(exc) if isinstance(exc,RuntimeError) and re.fullmatch(r'Meta HTTP \d+: [0-9?]+',str(exc)) else 'falha'))
  # Unified Login grants Instagram assets directly to the integration system user.
  for ig in discover('me/assigned_instagram_accounts','id,username',token):
   add_profile(ig.get('id'),token)
  for scope in debug.get('granular_scopes',[]):
   if scope.get('scope')!='instagram_basic': continue
   for target in scope.get('target_ids',[])[:50]: add_profile(target,token)
  if not found:
   for page in discover('me/accounts','id,name,access_token,instagram_business_account{id,username}',token):
    ig=page.get('instagram_business_account') or {}
    add_profile(ig.get('id'),page.get('access_token') or token)
  if not found:
   app.logger.warning('Meta discovery: %s; token type=%s; scopes=%s', '; '.join(diagnostics)[:500],str(debug.get('type',''))[:30],','.join(x for x in debug.get('scopes',[]) if isinstance(x,str) and re.fullmatch(r'[a-z_]+',x))[:500])
   return finish('Login autorizado, mas nenhuma conta profissional foi identificada. Diagnóstico: '+ '; '.join(diagnostics)[:300])
  key=secrets.token_urlsafe(24); now=time.time()
  for k,v in list(PENDING.items()):
   if v['expires']<now: PENDING.pop(k,None)
  PENDING[key]={'client':pending['client'],'accounts':found,'expires':now+600}; session['meta_pending']=key
  return finish('Selecione a conta do Instagram que deseja vincular.')
 except Exception:
  return finish('Não foi possível concluir a autorização da Meta. Confira a configuração e tente novamente.')

@app.get('/api/meta/choices')
def meta_choices():
 v=PENDING.get(session.get('meta_pending',''),{})
 if v.get('expires',0)<time.time(): return jsonify(choices=[])
 return jsonify(choices=[{'id':a['ig_id'],'username':a['username']} for a in v['accounts'].values()])

@app.post('/api/meta/select')
def meta_select():
 key=session.get('meta_pending',''); v=PENDING.get(key,{})
 if v.get('expires',0)<time.time(): abort(400)
 a=v['accounts'].get(str(request.json.get('id','')))
 if not a: abort(400)
 with db() as c:
  if not c.execute('SELECT 1 FROM clients WHERE id=?',(v['client'],)).fetchone(): abort(404)
 CONNECTED[v['client']]=a; PENDING.pop(key,None); session.pop('meta_pending',None)
 return jsonify(username=a['username'])

@app.post('/api/meta/disconnect/<id>')
def meta_disconnect(id):
 CONNECTED.pop(id,None); return jsonify(ok=True)

def storage(method,path,**kwargs):
 base=os.getenv('SUPABASE_URL','').rstrip('/'); key=os.getenv('SUPABASE_SECRET_KEY','')
 if not re.fullmatch(r'https://[a-z0-9]+\.supabase\.co',base) or not key.startswith('sb_secret_'): raise RuntimeError('Configuração Supabase inválida')
 h={'apikey':key}; h.update(kwargs.pop('headers',{}))
 r=requests.request(method,base+'/storage/v1/'+path,headers=h,timeout=90,**kwargs)
 if not r.ok: raise RuntimeError('Storage HTTP '+str(r.status_code))
 return r.json()
def stage(u,objects):
 if not u.startswith('/api/media/'): return u
 name=u.rsplit('/',1)[1]
 if not re.fullmatch(r'[a-f0-9]{32}\.(jpg|jpeg|png|webp|mp4|mov)',name): raise RuntimeError('Arquivo local inválido')
 f=UPLOAD/name
 if not f.is_file() or f.stat().st_size>50_000_000: raise RuntimeError('Arquivo ausente ou maior que 50 MB')
 bucket=os.getenv('SUPABASE_BUCKET','social-g8-media'); obj='publish/'+uuid.uuid4().hex+'/'+name; path=quote(bucket+'/'+obj,safe='/')
 with f.open('rb') as stream: storage('POST','object/'+path,data=stream,headers={'Content-Type':mimetypes.guess_type(name)[0] or 'application/octet-stream','x-upsert':'false'})
 objects.append(obj)
 signed=storage('POST','object/sign/'+path,json={'expiresIn':7200})['signedURL']
 if not signed.startswith('/object/sign/'): raise RuntimeError('URL assinada inesperada')
 return os.environ['SUPABASE_URL'].rstrip('/')+'/storage/v1'+signed
def cleanup(objects):
 if objects:
  try: storage('DELETE','object/'+quote(os.getenv('SUPABASE_BUCKET','social-g8-media'),safe=''),json={'prefixes':objects})
  except Exception: app.logger.warning('Limpeza de mídias temporárias pendente no Storage')
@app.post('/api/test-connection/<id>')
def test_connection(id):
 a=accounts().get(id,{})
 try:
  r=graph('GET',a['ig_id'],a['token'],{'fields':'id,username'}); return jsonify(username=r.get('username'),id=r.get('id'))
 except Exception: return jsonify(error='Não foi possível validar a conta. Confira o token e o ID.'),400
def publish(j):
 a=accounts().get(j['client'],{}); token=a['token']; kind=j['kind']; objects=[]
 if j['network']!='Instagram': raise RuntimeError('Publicação real disponível apenas para Instagram')
 original=json.loads(j['media'])
 if kind in ('image','carousel') and any(urlsplit(u).path.lower().endswith(('.png','.webp','.mp4','.mov')) for u in original): raise RuntimeError('Use imagens JPEG para feed e carrossel.')
 try:
  media=[stage(u,objects) for u in original]; base=a['ig_id']+'/media'; p={'caption':j['caption']}
  if kind=='carousel':
   children=[]
   for u in media:
    cid=graph('POST',base,token,{'image_url':u,'is_carousel_item':'true'})['id']; ready(cid,token); children.append(cid)
   p.update(media_type='CAROUSEL',children=','.join(children))
  elif kind=='reel': p.update(media_type='REELS',video_url=media[0])
  else: p['image_url']=media[0]
  cid=graph('POST',base,token,p)['id']; ready(cid,token)
  remote=graph('POST',a['ig_id']+'/media_publish',token,{'creation_id':cid})['id']
 except Exception:
  # Keep temporary objects for manual review on uncertain outcome.
  raise
 cleanup(objects)
 return remote
def tick():
 with LOCK:
  with db() as c:
   j=c.execute("SELECT * FROM jobs WHERE status='agendado' AND due<=? ORDER BY due LIMIT 1",(datetime.now(timezone.utc).isoformat(),)).fetchone()
   if not j:return
   r=c.execute("UPDATE jobs SET status='enviando' WHERE id=? AND status='agendado'",(j['id'],))
   if not r.rowcount: return
  try:
   live=bool(j['real'])
   if live and os.getenv('LIVE_PUBLISH')!='1': raise RuntimeError('Modo real desativado; revise o agendamento.')
   remote=publish(j) if live else 'demo-'+j['id']; status='publicado' if live else 'simulado'; error=''
  except Exception as e: status='revisar'; remote=''; error=str(e) if isinstance(e,RuntimeError) else 'Falha de configuração ou conexão; confira a rede antes de reenviar.'
  with db() as c:c.execute('UPDATE jobs SET status=?,error=?,remote=? WHERE id=?',(status,error,remote,j['id']))
def worker():
 while True:
  try:tick()
  except Exception: app.logger.exception('Falha no agendador')
  time.sleep(10)
threading.Thread(target=worker,daemon=True).start()
if __name__=='__main__':
 app.run(host='127.0.0.1',port=8080,debug=False)
