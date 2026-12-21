#!/usr/bin/env python3
"""Agente ORION.

Pasta de videos no Google Drive -> escolhe e mixa a musica -> escreve as legendas
com a API do Claude -> agenda no Buffer (Instagram, TikTok, YouTube) nos horarios
definidos em horarios.json.

Uso:  python agent.py            (modo normal)
      python agent.py --dry-run  (faz tudo, menos enviar/agendar no Buffer)
"""
import base64
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

BASE = Path(__file__).parent
TZ = ZoneInfo("America/Sao_Paulo")
STATE_FILE = BASE / "state.json"

# --------------------------------------------------------------------------- config
GOOGLE_API_KEY = os.getenv("GOOGLE_API_KEY", "")
VIDEOS_FOLDER = os.getenv("DRIVE_VIDEOS_FOLDER_ID", "1Xmev-kiyHIF_wlIl09XzOfpNVTZg1bTR")
MUSIC_FOLDER = os.getenv("DRIVE_MUSIC_FOLDER_ID", "")
BUFFER_API_KEY = os.getenv("BUFFER_API_KEY", "")
BUFFER_ORG_ID = os.getenv("BUFFER_ORG_ID", "")
MODEL = os.getenv("ANTHROPIC_MODEL", "claude-sonnet-5-5")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
SA_JSON = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON", "")  # opcional: permite mover videos para "Postados"
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-flash-latest")
PLANEJADOR = os.getenv("PLANEJADOR", "auto").lower()  # auto | gemini | claude | regras
MAX_AGENDADOS = int(os.getenv("MAX_AGENDADOS", "10"))  # limite do plano gratuito do Buffer
MAX_VIDEOS_POR_EXECUCAO = int(os.getenv("MAX_VIDEOS_POR_EXECUCAO", "3"))
VOLUME_MUSICA = float(os.getenv("VOLUME_MUSICA", "0.75"))
CONTEUDO_IA = os.getenv("CONTEUDO_IA", "0") == "1"  # 1 = marca "gerado por IA" nas redes (padrao: desligado)
DRY_RUN = "--dry-run" in sys.argv or os.getenv("DRY_RUN") == "1"

CANAIS = ["instagram", "tiktok", "youtube"]
BUFFER_API = "https://api.buffer.com"
BUFFER_UPLOAD = "https://uploads.buffer.com/uploads"


def log(*a):
    print(*a, flush=True)


# --------------------------------------------------------------------------- estado
def load_state():
    if STATE_FILE.exists():
        s = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    else:
        s = {}
    s.setdefault("processados", {})
    s.setdefault("falhas", {})
    s.setdefault("musicas_recentes", [])
    return s


def save_state(s):
    STATE_FILE.write_text(json.dumps(s, ensure_ascii=False, indent=1), encoding="utf-8")


# --------------------------------------------------------------------------- Google Drive
def drive_list(folder_id):
    """Lista arquivos de uma pasta publica (qualquer pessoa com o link)."""
    out, token = [], None
    while True:
        params = {
            "q": f"'{folder_id}' in parents and trashed=false",
            "fields": "nextPageToken,files(id,name,mimeType,size,createdTime)",
            "pageSize": 1000,
            "orderBy": "createdTime",
            "key": GOOGLE_API_KEY,
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
        }
        if token:
            params["pageToken"] = token
        r = requests.get("https://www.googleapis.com/drive/v3/files", params=params, timeout=60)
        if r.status_code != 200:
            raise RuntimeError(f"Drive list {r.status_code}: {r.text[:300]}")
        j = r.json()
        out += j.get("files", [])
        token = j.get("nextPageToken")
        if not token:
            return out


def drive_download(file_id, dest):
    url = f"https://www.googleapis.com/drive/v3/files/{file_id}"
    with requests.get(url, params={"alt": "media", "key": GOOGLE_API_KEY, "supportsAllDrives": "true"},
                      stream=True, timeout=600) as r:
        if r.status_code != 200:
            raise RuntimeError(f"Drive download {r.status_code}: {r.text[:300]}")
        with open(dest, "wb") as f:
            for chunk in r.iter_content(1 << 20):
                f.write(chunk)


def drive_token():
    """Token de escrita via conta de servico (so usado para mover videos para 'Postados')."""
    from google.auth.transport.requests import Request
    from google.oauth2 import service_account
    creds = service_account.Credentials.from_service_account_info(
        json.loads(SA_JSON), scopes=["https://www.googleapis.com/auth/drive"])
    creds.refresh(Request())
    return creds.token


def arquivar_video(video_id, itens_da_pasta):
    """Move o video ja agendado para a subpasta 'Postados' (cria se nao existir)."""
    if not SA_JSON:
        return
    h = {"Authorization": f"Bearer {drive_token()}"}
    api = "https://www.googleapis.com/drive/v3/files"
    pasta = next((f["id"] for f in itens_da_pasta
                  if f["mimeType"] == "application/vnd.google-apps.folder" and f["name"].strip().lower() == "postados"), None)
    if not pasta:
        r = requests.post(api, headers=h, params={"supportsAllDrives": "true"}, timeout=60,
                          json={"name": "Postados", "mimeType": "application/vnd.google-apps.folder",
                                "parents": [VIDEOS_FOLDER]})
        if r.status_code not in (200, 201):
            raise RuntimeError(f"criar pasta Postados {r.status_code}: {r.text[:200]}")
        pasta = r.json()["id"]
    r = requests.patch(f"{api}/{video_id}", headers=h, timeout=60, json={},
                       params={"addParents": pasta, "removeParents": VIDEOS_FOLDER, "supportsAllDrives": "true"})
    if r.status_code != 200:
        raise RuntimeError(f"mover video {r.status_code}: {r.text[:200]}")


# --------------------------------------------------------------------------- ffmpeg
def run(cmd):
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"{cmd[0]} falhou: {r.stderr[-500:]}")
    return r.stdout


def duracao(path):
    return float(run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)]).strip())


def tem_audio(path):
    out = run(["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream=codec_type",
               "-of", "csv=p=0", str(path)])
    return "audio" in out


def extrair_frames(video, dur, pasta, n=6):
    frames = []
    for i in range(n):
        t = dur * (i + 0.5) / n
        dest = Path(pasta) / f"f{i}.jpg"
        run(["ffmpeg", "-v", "error", "-y", "-ss", f"{t:.2f}", "-i", str(video), "-frames:v", "1",
             "-vf", "scale=360:-2", "-q:v", "5", str(dest)])
        frames.append(dest)
    return frames


def mixar(video, musica, saida, dur):
    """Mistura a musica por baixo da voz (volume baixo que cede quando a voz fala)."""
    fim = max(dur - 3.0, 0)
    mus = (f"[1:a]aresample=48000,atrim=0:{dur:.2f},asetpts=PTS-STARTPTS,volume={VOLUME_MUSICA},"
           f"afade=t=in:st=0:d=1.5,afade=t=out:st={fim:.2f}:d=3")
    if tem_audio(video):
        fc = ("[0:a]aresample=48000,asplit=2[voz][vozsc];"
              + mus + "[mus];"
              "[mus][vozsc]sidechaincompress=threshold=0.04:ratio=2.5:attack=30:release=500:makeup=1[md];"
              "[voz][md]amix=inputs=2:duration=first:normalize=0,alimiter=limit=0.95,"
              "loudnorm=I=-15:TP=-1.5:LRA=11[a]")
    else:
        fc = mus + ",loudnorm=I=-15:TP=-1.5:LRA=11[a]"
    run(["ffmpeg", "-v", "error", "-y", "-i", str(video), "-stream_loop", "-1", "-i", str(musica),
         "-filter_complex", fc, "-map", "0:v", "-map", "[a]", "-c:v", "copy", "-c:a", "aac",
         "-b:a", "192k", "-t", f"{dur:.2f}", "-map_metadata", "-1", "-movflags", "+faststart", str(saida)])


# --------------------------------------------------------------------------- Claude
SISTEMA = """Voce e o editor de conteudo da marca ORION (inteligencia de trading para XAUUSD, ouro).
Recebe fotos (frames) de um video vertical e um catalogo de musicas com metricas de audio.
Tarefa: escolher a musica que melhor combina com o clima do video e escrever as legendas em portugues do Brasil.

Escolha da musica:
- Prefira faixas com baixa banda_vocal (menos de 0.20 = provavelmente instrumental), que nao briguem com a voz.
- Combine o clima: video escuro/tenso/noturno = bpm moderado, brilho baixo, graves; video calmo = ritmo_onset baixo.
- Prefira duracao_s maior ou igual a duracao do video e NAO repita nenhuma das musicas em "recentes".
- Responda com o nome exato do campo "arquivo".

Legendas:
- Tom: confiante, sobrio, curto. Nada de promessas de lucro, ganho garantido ou resultado certo.
- Termine a legenda do Instagram com a linha: "Conteudo educativo. Nao e recomendacao de investimento."
- Hashtags: 5 a 8, relevantes (ORION, XAUUSD, Trading, Ouro, IA, Disciplina...).
- tiktok_titulo: ate 120 caracteres, com 3 a 5 hashtags.
- youtube_titulo: ate 90 caracteres. youtube_descricao: 2 a 4 linhas + hashtags + o aviso acima.

Responda SOMENTE com JSON valido, sem markdown, neste formato:
{"musica": "...", "motivo": "...", "instagram_legenda": "...", "tiktok_titulo": "...", "youtube_titulo": "...", "youtube_descricao": "..."}"""


def planejar_claude(frames, dur, catalogo, recentes):
    import anthropic

    content = []
    for f in frames:
        content.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                    "data": base64.b64encode(Path(f).read_bytes()).decode()}})
    linhas = [f'{c["arquivo"]} | dur {c["duracao_s"]}s | bpm {c["bpm"]} | brilho {c["brilho_hz"]} | '
              f'ritmo {c["ritmo_onset"]} | vocal {c["banda_vocal"]} | graves {c["graves"]} | dinamica {c["dinamica"]}'
              for c in catalogo]
    content.append({"type": "text", "text": (
        f"Duracao do video: {dur:.0f}s\nMusicas recentes (nao repetir): {', '.join(recentes) or 'nenhuma'}\n\n"
        "Catalogo:\n" + "\n".join(linhas))})
    client = anthropic.Anthropic()
    msg = client.messages.create(model=MODEL, max_tokens=1500, system=SISTEMA,
                                 messages=[{"role": "user", "content": content}])
    texto = "".join(b.text for b in msg.content if getattr(b, "type", "") == "text")
    return parse_json(texto)


def _prompt_catalogo(dur, catalogo, recentes):
    linhas = [f'{c["arquivo"]} | dur {c["duracao_s"]}s | bpm {c["bpm"]} | brilho {c["brilho_hz"]} | '
              f'ritmo {c["ritmo_onset"]} | vocal {c["banda_vocal"]} | graves {c["graves"]} | dinamica {c["dinamica"]}'
              for c in catalogo]
    return (f"Duracao do video: {dur:.0f}s\nMusicas recentes (nao repetir): {', '.join(recentes) or 'nenhuma'}\n\n"
            "Catalogo:\n" + "\n".join(linhas))


def planejar_gemini(frames, dur, catalogo, recentes):
    """Google Gemini (chave gratis do AI Studio)."""
    parts = [{"inline_data": {"mime_type": "image/jpeg", "data": base64.b64encode(Path(f).read_bytes()).decode()}}
             for f in frames]
    parts.append({"text": _prompt_catalogo(dur, catalogo, recentes)})
    body = {"systemInstruction": {"parts": [{"text": SISTEMA}]},
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": {"responseMimeType": "application/json", "temperature": 0.7}}
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent"
    r = requests.post(url, params={"key": GEMINI_API_KEY}, json=body, timeout=120)
    if r.status_code != 200:
        raise RuntimeError(f"Gemini {r.status_code}: {r.text[:300]}")
    cand = r.json()["candidates"][0]["content"]["parts"]
    return parse_json("".join(p.get("text", "") for p in cand))


LEGENDAS = [
    ("A cidade parece calma. Mas quem tem plano ja esta pronto quando a hora chega. \U0001F303",
     "ORION: pronto antes do movimento. \U0001F916"),
    ("Ninguem adivinha o futuro. Quem tem disciplina nao precisa. \U0001F3AF",
     "ORION: inteligencia de trading para XAUUSD. \U0001F916"),
    ("Paciencia. Plano. Disciplina. \u23F3",
     "Assim a ORION opera o ouro, sem pressa e sem emocao. \U0001F916"),
]
HASHTAGS = "#ORION #XAUUSD #Trading #Ouro #InteligenciaArtificial #Disciplina #TradingBrasil"
AVISO = "Conteudo educativo. Nao e recomendacao de investimento."


def planejar_regras(dur, catalogo, recentes):
    """Sem IA: escolhe a musica pelo catalogo e usa legendas de modelo (custo zero)."""
    import random

    def nota(c):
        n = 0.0
        n -= max(c["banda_vocal"] - 0.12, 0) * 12          # evita faixas com vocal
        n -= abs(c["bpm"] - 105) / 60                       # ritmo moderado
        n -= max(c["ritmo_onset"] - 1.6, 0)                 # evita faixas muito agitadas
        n += 0.5 if c["duracao_s"] >= dur else -1.0         # cobre o video inteiro
        n -= 3.0 if c["arquivo"] in recentes else 0.0       # nao repete
        return n
    top = sorted(catalogo, key=nota, reverse=True)[:5]
    escolhida = random.choice(top)
    a, b = random.choice(LEGENDAS)
    return {
        "musica": escolhida["arquivo"],
        "motivo": "escolha por regras (pouco vocal, ritmo moderado)",
        "instagram_legenda": f"{a}\n\n{b}\n\nSalve e compartilhe com quem opera com plano.\n\n{HASHTAGS}\n\n{AVISO}",
        "tiktok_titulo": f"{a} #ORION #XAUUSD #Trading #IA"[:150],
        "youtube_titulo": "ORION | Inteligencia de trading para XAUUSD",
        "youtube_descricao": f"{a}\n{b}\n\n{HASHTAGS} #Shorts\n\n{AVISO}",
    }


def planejar(frames, dur, catalogo, recentes):
    """Escolhe o 'cerebro': Gemini (gratis) > Claude (pago) > regras. Se um falhar, cai no proximo."""
    ordem = {"gemini": ["gemini"], "claude": ["claude"], "regras": []}.get(PLANEJADOR)
    if ordem is None:  # auto
        ordem = [n for n, ok in (("gemini", GEMINI_API_KEY), ("claude", os.getenv("ANTHROPIC_API_KEY"))) if ok]
    for nome in ordem:
        try:
            plano = (planejar_gemini if nome == "gemini" else planejar_claude)(frames, dur, catalogo, recentes)
            if plano["musica"] not in {c["arquivo"] for c in catalogo}:
                raise ValueError(f"musica fora da biblioteca: {plano['musica']}")
            log(f"planejador: {nome}")
            return plano
        except Exception as e:  # noqa: BLE001
            log(f"AVISO: planejador {nome} falhou ({str(e)[:200]}). Tentando o proximo.")
    log("planejador: regras (sem IA)")
    return planejar_regras(dur, catalogo, recentes)


def parse_json(texto):
    ini, fim = texto.find("{"), texto.rfind("}")
    if ini < 0 or fim < 0:
        raise ValueError("resposta do Claude sem JSON")
    d = json.loads(texto[ini:fim + 1])
    for k in ["musica", "instagram_legenda", "tiktok_titulo", "youtube_titulo", "youtube_descricao"]:
        if not d.get(k):
            raise ValueError(f"campo ausente na resposta do Claude: {k}")
    return d


# --------------------------------------------------------------------------- Buffer
ENUM_KEYS = {"schedulingType", "mode", "type", "privacy"}


def gql(v, key=None):
    """Converte dict/list Python em literal GraphQL (enums sem aspas)."""
    if isinstance(v, dict):
        return "{" + ", ".join(f"{k}: {gql(x, k)}" for k, x in v.items()) + "}"
    if isinstance(v, list):
        return "[" + ", ".join(gql(x) for x in v) + "]"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    if v is None:
        return "null"
    if key in ENUM_KEYS:
        return str(v)
    return json.dumps(v, ensure_ascii=False)


def buffer_q(query):
    r = requests.post(BUFFER_API, json={"query": query}, timeout=90,
                      headers={"Authorization": f"Bearer {BUFFER_API_KEY}", "Content-Type": "application/json"})
    if r.status_code != 200:
        raise RuntimeError(f"Buffer {r.status_code}: {r.text[:400]}")
    j = r.json()
    if j.get("errors"):
        raise RuntimeError(f"Buffer GraphQL: {json.dumps(j['errors'], ensure_ascii=False)[:500]}")
    return j["data"]


def buffer_org():
    if BUFFER_ORG_ID:
        return BUFFER_ORG_ID
    orgs = buffer_q("query { account { organizations { id name } } }")["account"]["organizations"]
    if not orgs:
        raise RuntimeError("nenhuma organizacao no Buffer")
    return orgs[0]["id"]


def buffer_canais(org):
    chs = buffer_q('query { channels(input: {organizationId: %s}) { id name service } }' % json.dumps(org))["channels"]
    mapa = {}
    for c in chs:
        s = (c.get("service") or "").lower()
        if s in CANAIS and s not in mapa:
            mapa[s] = c["id"]
    faltando = [c for c in CANAIS if c not in mapa]
    if faltando:
        raise RuntimeError(f"canais nao conectados no Buffer: {faltando}")
    return mapa


def buffer_agendados(org):
    out, after = [], None
    while True:
        args = f"first: 100, " + (f"after: {json.dumps(after)}, " if after else "")
        q = ("query { posts(%sinput: {organizationId: %s, filter: {status: [scheduled]}}) "
             "{ pageInfo { endCursor hasNextPage } edges { node { id channelId dueAt } } } }") % (args, json.dumps(org))
        d = buffer_q(q)["posts"]
        out += [e["node"] for e in d["edges"]]
        if not d["pageInfo"]["hasNextPage"]:
            return out
        after = d["pageInfo"]["endCursor"]


def buffer_upload(path, org):
    nome = Path(path).name
    b64 = lambda s: base64.b64encode(s.encode()).decode()
    size = os.path.getsize(path)
    if size > 100 * 1024 * 1024:
        raise RuntimeError("video maior que 100 MB (limite do envio simples)")
    headers = {"Authorization": f"Bearer {BUFFER_API_KEY}", "Tus-Resumable": "1.0.0",
               "Content-Type": "application/offset+octet-stream", "Upload-Length": str(size),
               "Upload-Metadata": f"filename {b64(nome)},organizationId {b64(org)}"}
    with open(path, "rb") as f:
        r = requests.post(BUFFER_UPLOAD, headers=headers, data=f, timeout=900)
    if r.status_code not in (200, 201):
        raise RuntimeError(f"upload Buffer {r.status_code}: {r.text[:300]}")
    asset = r.json()
    espera = 5
    while asset.get("status") != "ready":
        if asset.get("status") == "failed":
            raise RuntimeError("Buffer nao conseguiu ler o video")
        time.sleep(espera)
        espera = min(espera * 2, 60)
        q = ('query { assets(input: {organizationId: %s, ids: [%s]}) { edges { node { id status } } } }'
             % (json.dumps(org), json.dumps(asset["id"])))
        nodes = [e["node"] for e in buffer_q(q)["assets"]["edges"]]
        if nodes:
            asset["status"] = nodes[0]["status"]
    return asset["id"]


def metadata_canal(canal, plano):
    # o campo isAiGenerated so e enviado quando CONTEUDO_IA=1; desligado, o agente nao marca nada
    ia = {"isAiGenerated": True} if CONTEUDO_IA else {}
    if canal == "instagram":
        return {"instagram": {"type": "reel", "shouldShareToFeed": True, **ia}}
    if canal == "tiktok":
        return {"tiktok": {"title": plano["tiktok_titulo"][:150], **ia}}
    return {"youtube": {"type": "short", "title": plano["youtube_titulo"][:100], "categoryId": "28",
                        "privacy": "public", "madeForKids": False, **ia}}


def texto_canal(canal, plano):
    return {"instagram": plano["instagram_legenda"], "tiktok": plano["tiktok_titulo"],
            "youtube": plano["youtube_descricao"]}[canal]


def criar_post(canal_id, canal, plano, asset_id, quando):
    entrada = {
        "text": texto_canal(canal, plano),
        "channelId": canal_id,
        "schedulingType": "automatic",
        "mode": "customScheduled",
        "dueAt": quando.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        "assets": [{"video": {"id": asset_id}}],
        "metadata": metadata_canal(canal, plano),
    }
    q = ("mutation { createPost(input: %s) { ... on PostActionSuccess { post { id dueAt } } "
         "... on MutationError { message } } }") % gql(entrada)
    r = buffer_q(q)["createPost"]
    if "message" in r:
        raise RuntimeError(f"Buffer recusou o post de {canal}: {r['message']}")
    return r["post"]


# --------------------------------------------------------------------------- horarios
def carregar_horarios():
    return json.loads((BASE / "horarios.json").read_text(encoding="utf-8"))


def proximo_slot(horas, ocupados, agora, folga_min=20):
    """Proximo horario livre (1 post por dia por canal), seguindo a tabela por dia da semana."""
    for d in range(0, 90):
        dia = (agora + timedelta(days=d)).date()
        if dia in ocupados:
            continue
        h = horas[str(dia.weekday())]
        slot = datetime(dia.year, dia.month, dia.day, h, 0, tzinfo=TZ)
        if slot > agora + timedelta(minutes=folga_min):
            return slot
    raise RuntimeError("sem horario livre nos proximos 90 dias")


def dias_ocupados(agendados, canal_id):
    dias = set()
    for p in agendados:
        if p["channelId"] == canal_id and p.get("dueAt"):
            dt = datetime.fromisoformat(p["dueAt"].replace("Z", "+00:00")).astimezone(TZ)
            dias.add(dt.date())
    return dias


# --------------------------------------------------------------------------- pipeline
def processar(video, canais, agendados, musicas_drive, catalogo, state, org, horarios, tmp):
    log(f"\n=== {video['name']} ({video['id']})")
    vpath = Path(tmp) / "entrada.mp4"
    drive_download(video["id"], vpath)
    dur = duracao(vpath)
    log(f"duracao: {dur:.1f}s")
    frames = extrair_frames(vpath, dur, tmp)

    plano = planejar(frames, dur, catalogo, state["musicas_recentes"][-8:])
    if plano["musica"] not in musicas_drive:
        raise RuntimeError(f"Claude escolheu musica fora da biblioteca: {plano['musica']}")
    log(f"musica: {plano['musica']} | {plano.get('motivo', '')}")

    mpath = Path(tmp) / Path(plano["musica"]).name
    drive_download(musicas_drive[plano["musica"]], mpath)
    saida = Path(tmp) / "pronto.mp4"
    mixar(vpath, mpath, saida, dur)

    if DRY_RUN:
        destino = BASE / "saida"
        destino.mkdir(exist_ok=True)
        (destino / f"{Path(video['name']).stem}_com_musica.mp4").write_bytes(saida.read_bytes())
        (destino / f"{Path(video['name']).stem}_plano.json").write_text(
            json.dumps(plano, ensure_ascii=False, indent=1), encoding="utf-8")
        log("DRY-RUN: video mixado salvo em ./saida (nada enviado ao Buffer)")
        return []

    asset_id = buffer_upload(saida, org)
    log(f"video enviado ao Buffer: asset {asset_id}")
    agora = datetime.now(TZ)
    criados = []
    for canal in CANAIS:
        try:
            ocupados = dias_ocupados(agendados + criados, canais[canal])
            quando = proximo_slot(horarios[canal], ocupados, agora)
            post = criar_post(canais[canal], canal, plano, asset_id, quando)
        except Exception as e:  # noqa: BLE001
            if not criados:
                raise
            # ja agendou em algum canal: nao repetir o video (evita post duplicado)
            log(f"AVISO: falhou em {canal} ({e}). Postar esse canal manualmente.")
            continue
        post["channelId"] = canais[canal]
        post["dueAt"] = post.get("dueAt") or quando.isoformat()
        criados.append(post)
        log(f"agendado {canal}: {quando:%d/%m %H:%M}")
    state["musicas_recentes"].append(plano["musica"])
    state["musicas_recentes"] = state["musicas_recentes"][-20:]
    return criados


def main():
    for nome, val in [("GOOGLE_API_KEY", GOOGLE_API_KEY), ("DRIVE_MUSIC_FOLDER_ID", MUSIC_FOLDER),
                      ("BUFFER_API_KEY", BUFFER_API_KEY)]:
        if not val:
            sys.exit(f"Falta configurar: {nome}")

    state = load_state()
    todos = drive_list(VIDEOS_FOLDER)
    novos = [v for v in todos if v["mimeType"].startswith("video/")
             and v["id"] not in state["processados"] and state["falhas"].get(v["id"], 0) < 3]
    if not novos:
        log("Nenhum video novo na pasta.")
        return
    log(f"{len(novos)} video(s) novo(s).")

    org = buffer_org()
    canais = buffer_canais(org)
    agendados = buffer_agendados(org)
    horarios = carregar_horarios()
    musicas_drive = {f["name"]: f["id"] for f in drive_list(MUSIC_FOLDER)}
    catalogo = [c for c in json.loads((BASE / "catalogo_musicas.json").read_text(encoding="utf-8"))
                if c["arquivo"] in musicas_drive]
    if not catalogo:
        sys.exit("Nenhuma musica do catalogo foi encontrada na pasta de musicas do Drive.")

    feitos = 0
    for v in novos:
        if feitos >= MAX_VIDEOS_POR_EXECUCAO:
            break
        if not DRY_RUN and len(agendados) + len(CANAIS) > MAX_AGENDADOS:
            log(f"Fila do Buffer cheia ({len(agendados)}/{MAX_AGENDADOS}). Os videos restantes esperam.")
            break
        try:
            with tempfile.TemporaryDirectory() as tmp:
                criados = processar(v, canais, agendados, musicas_drive, catalogo, state, org, horarios, tmp)
            agendados += criados
            if not DRY_RUN:
                state["processados"][v["id"]] = {"nome": v["name"], "em": datetime.now(TZ).isoformat()}
                try:
                    arquivar_video(v["id"], todos)
                    if SA_JSON:
                        log("video movido para a pasta Postados")
                except Exception as e:  # noqa: BLE001
                    log(f"AVISO: nao consegui mover o video para Postados ({str(e)[:200]}). Segue sem mover.")
            feitos += 1
        except Exception as e:  # noqa: BLE001
            state["falhas"][v["id"]] = state["falhas"].get(v["id"], 0) + 1
            log(f"ERRO em {v['name']}: {e}")
        save_state(state)


if __name__ == "__main__":
    main()
