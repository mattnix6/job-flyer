import base64, io, re, zlib
from datetime import datetime
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel
from PIL import Image, ImageDraw, ImageFont

app = FastAPI(title="Job Flyer Pillow Renderer", version="1.0.0")

PALETTES = {
    "blue": dict(main="#1D4ED8", dark="#0B1F8F", light="#BFD3F5", word="royal blue"),
    "green": dict(main="#16A34A", dark="#14532D", light="#BBF7D0", word="emerald green"),
    "orange": dict(main="#EA580C", dark="#7C2D12", light="#FED7AA", word="orange"),
    "purple": dict(main="#7C3AED", dark="#3B0764", light="#DDD6FE", word="purple"),
    "teal": dict(main="#0D9488", dark="#134E4A", light="#99F6E4", word="teal"),
    "red": dict(main="#DC2626", dark="#7F1D1D", light="#FECACA", word="crimson red"),
}
TEXT = "#1E293B"
SMALL_WORDS = {"de", "du", "des", "la", "le", "les", "et", "en", "à", "au", "aux", "pour", "sur"}

class RenderRequest(BaseModel):
    job_data: dict
    photo_base64: str


def as_list(value):
    if not value: return []
    if isinstance(value, str): return [value]
    return [str(v) for v in value if v]


def load_font(size: int, bold: bool = False):
    names = (["fonts/Poppins-ExtraBold.ttf", "fonts/Montserrat-ExtraBold.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"] if bold else
             ["fonts/Poppins-Regular.ttf", "fonts/Montserrat-Regular.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"])
    for name in names:
        try: return ImageFont.truetype(name, size)
        except OSError: pass
    return ImageFont.load_default()


def wrap_lines(draw, text, font, max_width):
    lines, current = [], ""
    for word in str(text).split():
        candidate = f"{current} {word}".strip()
        if draw.textlength(candidate, font=font) <= max_width: current = candidate
        else:
            if current: lines.append(current)
            current = word
    if current: lines.append(current)
    return lines


def smooth_ellipse(canvas, bbox, color, scale=3):
    w, h = canvas.size
    mask = Image.new("L", (w*scale, h*scale), 0)
    ImageDraw.Draw(mask).ellipse([v*scale for v in bbox], fill=255)
    mask = mask.resize((w, h), Image.Resampling.LANCZOS)
    canvas.paste(Image.new("RGB", (w, h), color), (0, 0), mask)


def draw_icon(canvas, kind, x, y, color, size=64):
    d = ImageDraw.Draw(canvas); s = size; cx, cy = x+s/2, y+s/2; white = "#FFFFFF"
    d.ellipse([x, y, x+s, y+s], fill=color)
    if kind == "pin":
        d.ellipse([cx-.18*s,cy-.24*s,cx+.18*s,cy+.12*s],fill=white); d.polygon([(cx-.15*s,cy+.04*s),(cx+.15*s,cy+.04*s),(cx,cy+.30*s)],fill=white); d.ellipse([cx-.07*s,cy-.13*s,cx+.07*s,cy+.01*s],fill=color)
    elif kind == "books":
        d.polygon([(cx,cy-.26*s),(cx+.32*s,cy-.08*s),(cx,cy+.10*s),(cx-.32*s,cy-.08*s)],fill=white); d.polygon([(cx-.17*s,cy),(cx+.17*s,cy),(cx+.17*s,cy+.16*s),(cx,cy+.26*s),(cx-.17*s,cy+.16*s)],fill=white); d.line([cx+.26*s,cy-.05*s,cx+.26*s,cy+.18*s],fill=white,width=max(2,s//20))
    elif kind == "user":
        d.ellipse([cx-.11*s,cy-.27*s,cx+.11*s,cy-.05*s],fill=white); d.pieslice([cx-.24*s,cy,cx+.24*s,cy+.48*s],180,360,fill=white)
    elif kind == "calendar":
        d.rounded_rectangle([cx-.26*s,cy-.22*s,cx+.26*s,cy+.26*s],radius=max(2,s//12),fill=white); d.line([cx-.26*s,cy-.08*s,cx+.26*s,cy-.08*s],fill=color,width=max(2,s//14))
        for i in range(3):
            for j in range(2):
                px,py=cx-.17*s+i*.14*s,cy+j*.12*s; d.rectangle([px,py,px+.08*s,py+.07*s],fill=color)
    elif kind == "mail":
        d.rounded_rectangle([cx-.28*s,cy-.18*s,cx+.28*s,cy+.18*s],radius=max(2,s//16),fill=white); d.line([cx-.26*s,cy-.14*s,cx,cy+.04*s,cx+.26*s,cy-.14*s],fill=color,width=max(2,s//20))
    elif kind == "briefcase":
        d.rounded_rectangle([cx-.28*s,cy-.12*s,cx+.28*s,cy+.24*s],radius=max(2,s//14),fill=white); d.rounded_rectangle([cx-.10*s,cy-.24*s,cx+.10*s,cy-.12*s],radius=2,outline=white,width=max(2,s//22)); d.line([cx-.28*s,cy+.04*s,cx+.28*s,cy+.04*s],fill=color,width=max(2,s//24))
    elif kind == "list":
        for k in range(3):
            ly=cy-.18*s+k*.18*s; d.ellipse([cx-.26*s,ly-.03*s,cx-.20*s,ly+.03*s],fill=white); d.line([cx-.12*s,ly,cx+.26*s,ly],fill=white,width=max(2,s//20))
    else:
        d.rounded_rectangle([cx-.20*s,cy-.27*s,cx+.20*s,cy+.27*s],radius=max(2,s//14),fill=white)
        for k in range(3):
            ly=cy-.14*s+k*.13*s; d.line([cx-.12*s,ly,cx+.12*s,ly],fill=color,width=max(2,s//22))


def render_content(canvas, data, pal, scale, y0=60):
    draw=ImageDraw.Draw(canvas)
    def S(v): return max(10,int(v*scale))
    x,max_w,y=70,520,y0
    if data.get("company"):
        draw.text((x,y),str(data["company"]).upper(),fill=pal["main"],font=load_font(S(24),True)); y+=S(50)
    title=data.get("title",""); t_size=S(78); longest=max(str(title).split(),key=len,default="")
    while t_size>30 and draw.textlength(longest,font=load_font(t_size,True))>max_w: t_size-=2
    title_font=load_font(t_size,True)
    for line in wrap_lines(draw,title,title_font,max_w): draw.text((x,y),line,fill=pal["dark"],font=title_font); y+=int(t_size*1.15)
    y+=S(20)
    blocks=[("pin","Lieu",as_list(data.get("location"))),("list","Missions",as_list(data.get("missions"))),("books","Niveau requis",as_list(data.get("level"))),("user","Profil recherché",as_list(data.get("profile"))),("briefcase","Expérience requise",as_list(data.get("experience"))),("handshake","Type de contrat",as_list(data.get("contract")))]
    if data.get("deadline"): blocks.append(("calendar","Date limite",as_list(data["deadline"])))
    if data.get("contact"): blocks.append(("mail","Candidature",as_list(data["contact"])))
    head_f,item_f=load_font(S(26),True),load_font(S(24)); tx=x+100
    for icon,heading,items in blocks:
        if not items: continue
        top=y; draw_icon(canvas,icon,x,y+10,pal["main"],size=S(64)); draw.text((tx,y),heading,fill=pal["dark"],font=head_f); y+=S(38)
        for it in items:
            txt=f"• {str(it).lstrip('•-* ').strip()}" if len(items)>1 else str(it)
            for ln in wrap_lines(draw,txt,item_f,max_w-100): draw.text((tx,y),ln,fill=TEXT,font=item_f); y+=S(31)
            y+=S(4)
        draw.rectangle([tx-20,top,tx-17,y-4],fill=pal["dark"]); y+=S(14); draw.line([x,y,x+max_w,y],fill=pal["light"],width=3); y+=S(20)
    return y


def build_flyer(data, photo_bytes):
    w=h=1200; theme=data.get("theme") if data.get("theme") in PALETTES else "blue"; pal=PALETTES[theme]
    canvas=Image.new("RGB",(w,h),"white")
    photo=Image.open(io.BytesIO(photo_bytes)).convert("RGB"); pw=700; ratio=pw/h
    if photo.width/photo.height>ratio:
        nw=int(photo.height*ratio); left=(photo.width-nw)//2; photo=photo.crop((left,0,left+nw,photo.height))
    else:
        nh=int(photo.width/ratio); top=(photo.height-nh)//2; photo=photo.crop((0,top,photo.width,top+nh))
    canvas.paste(photo.resize((pw,h),Image.Resampling.LANCZOS),(w-pw,0))
    smooth_ellipse(canvas,[-900,-400,790,1600],pal["main"]); smooth_ellipse(canvas,[-900,-400,760,1600],"white")
    scale=1.2; end=h
    while scale>0.5:
        scratch=Image.new("RGB",(w,h),"white"); end=render_content(scratch,data,pal,scale)
        if end<=h-50: break
        scale-=0.05
    y0=60+max(0,(h-50-end)//2); render_content(canvas,data,pal,scale,y0=y0)
    out=io.BytesIO(); canvas.save(out,format="PNG",optimize=True); return out.getvalue()

@app.get("/health")
def health(): return {"ok": True, "service": "pillow-renderer"}

@app.post("/render")
def render(req: RenderRequest):
    try:
        photo=base64.b64decode(req.photo_base64,validate=True)
        # Validate the image before attempting layout.
        with Image.open(io.BytesIO(photo)) as im: im.verify()
        png=build_flyer(req.job_data,photo)
        return {"success":True,"filename":f"offre_{datetime.now().strftime('%Y%m%d_%H%M%S')}.png","mime_type":"image/png","width":1200,"height":1200,"image_base64":base64.b64encode(png).decode("ascii"),"job":req.job_data}
    except Exception as exc:
        raise HTTPException(status_code=422,detail=f"Flyer rendering failed: {exc}")
