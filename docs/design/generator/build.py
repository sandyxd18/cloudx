import json, re, os, sys, zipfile
from fcb import *
HERE=os.path.dirname(os.path.abspath(__file__))
FE=os.path.join(HERE,"../../../services/dashboard/frontend/src")
SRCDOC=json.loads(zipfile.ZipFile(os.path.join(HERE,"../cloudx-dashboard.figcraft")).read("document.json"))["nodes"]
PAGES={p["file"]:p for p in json.load(open(os.path.join(HERE,"pages.json")))}
C=dict(head="#ebebf0",body="#c6c6cd",sec="#a4a4ad",link="#42b4ff",card="#161d26",border="#353c47",track="#424650",bg="#0f141a",ok="#2bb534",err="#ff5d64",stop="#8c8c94",inp="#8c8c94",div="#2a313b")
# ── routes & crumbs ──────────────────────────────────────────────
app=open(f"{FE}/App.jsx").read()
imports=dict(re.findall(r"import (\w+) from '\./pages/(\w+)\.jsx'",app))
routes=[]
for m in re.finditer(r'<Route path="([^"]+)" element=\{(?:<PrivateRoute>)?(?:user \? <Navigate[^:]*: )?<(\w+)',app):
    path,comp=m.groups()
    if comp in imports: routes.append(("/"+path.lstrip("/"),imports[comp]+".jsx"))
routes.insert(0,("/","Overview.jsx"))
lay=open(f"{FE}/components/Layout.jsx").read()
CRUMBS={}
for m in re.finditer(r"^\s*'([^']+)':\s*\[(.*)\],?\s*$",lay,re.M):
    CRUMBS[m.group(1)]=re.findall(r"text: '([^']+)'",m.group(2))
NAV=[]  # (section, [(text, href)])
for sm in re.finditer(r"text: '([^']+)',\s*defaultExpanded: (true|false),\s*items: \[(.*?)\]",lay,re.S):
    NAV.append((sm.group(1),sm.group(2)=="true",re.findall(r"text: '([^']+)',\s*href: '([^']+)'",sm.group(3))))
ALIAS={"/subnets":"/networks","/console":"/servers","/object-store":"/object-store"}
def nav_href(path):
    seg="/"+path.strip("/").split("/")[0] if path!="/" else "/"
    return ALIAS.get(seg,seg)
SECTION_OF={}
for sec,_,items in NAV:
    for t,h in items: SECTION_OF[h]=sec
DETAIL={"/servers":"web-frontend-02","/images":"ubuntu-24.04-server","/networks":"private-net","/routers":"router-main","/security-groups":"web-sg",
        "/volumes":"db-data-01","/snapshots":"db-data-snap-1120","/server-groups":"web-anti-affinity","/load-balancers":"web-lb","/dns":"example.internal.","/object-store":"backups","/console":"web-frontend-02"}
# ── text cleanup ─────────────────────────────────────────────────
WORD=re.compile(r"^[A-Za-z0-9 &:()/.,'’+\-…]+$")
def clean(t):
    if t is None: return None
    t=t.split(">")[-1] if ">" in t else t
    t=re.sub(r"\(\W*\)","",t)
    t=re.sub(r"\s+"," ",t).strip(" }{:")
    if re.search(r"[a-z]\(|\(\w*$",t) or (t and t[0].islower()): return None
    return t if t and WORD.match(t) and not re.search(r"\(\)|=>|set[A-Z]",t) else None
# ── doc helpers ──────────────────────────────────────────────────
d=Doc("CloudX console — all pages")
def graft(src_id,parent,**cl):
    i=d.graft(SRCDOC,src_id,parent)
    n=d.nodes[i]; n["transform"]=[1.0,0,0,1.0,0,0]
    dflt="fixed" if n["type"] in("vector","line") else "hug"
    n["child_layout"]=CL(cl.get("h",dflt),cl.get("v",dflt))
    return i
def recolor(i,color):
    n=d.nodes[i]
    for k in("strokes","fills"):
        if n.get(k) and k=="strokes": n[k]=[paint(color)]
    return i
def T(p,s,size=14,style="Regular",color=C["body"],**kw): return d.text(p,s,size,style,color,**kw)
def F(p,name,layout="vertical",**kw): return d.frame(p,name,layout,**kw)
def card(p,name,gap=16,pad=(16,20,20,20)):
    return F(p,name,fill=C["card"],stroke=C["border"],radius=16,pad=pad,gap=gap,sh="fill")
def button(p,label,primary=False,icon=None):
    b=F(p,"Button / "+("primary" if primary else "normal"),"horizontal",pad=(5,20,5,20),gap=6,cross="center",radius=20,fill=C["link"] if primary else None,stroke=C["link"],sw=2)
    if icon=="refresh": recolor(graft(105,b),C["bg"] if primary else C["link"])
    if label: T(b,label,14,"Bold",C["bg"] if primary else C["link"])
    return b
def icon_button(p):
    b=F(p,"Button / icon","horizontal",pad=(7,9,7,9),radius=20,stroke=C["link"],sw=2,cross="center",main="center",w=32,h=32,sh="fixed",sv="fixed")
    graft(105,b); return b
def h2header(p,title,desc=None,counter=None,actions=()):
    h=F(p,"Header","horizontal",main="spaceBetween",cross="min",sh="fill")
    l=F(h,"Title",gap=2,sh="fill")
    r=F(l,"Title row","horizontal",gap=6,cross="center")
    T(r,title,18,"Bold",C["head"])
    if counter: T(r,counter,18,"Regular",C["sec"])
    if desc: T(l,desc,14,"Regular",C["sec"])
    if actions:
        a=F(h,"Actions","horizontal",gap=8)
        for lab,prim in actions: button(a,lab,prim)
    return h
PRIMARY=re.compile(r"^(Create|Launch|Upload|Allocate|Store|Assign|Import|Add|Associate|Save|Sign in|Submit|Apply)",re.I)
# ── sample data ──────────────────────────────────────────────────
STATUS_SETS={"/servers":["ACTIVE","ACTIVE","SHUTOFF"],"/volumes":["available","in-use","available"],"/snapshots":["available","available","creating"],
             "/images":["active","active","queued"]}
OKW={"active","available","in-use","up","running","enabled","ok","online","complete","create_complete","success","delivered","paid","alarm_ok","ACTIVE","Running"}
def status_cell(p,val):
    v=val.lower()
    if v in {s.lower() for s in OKW}: col,ic=C["ok"],258
    elif v in("shutoff","stopped","down","disabled","inactive","no"): col,ic=C["stop"],288
    elif v in("error","failed","alarm"): col,ic=C["err"],288
    else: col,ic=C["link"],278
    w=F(p,"Status","horizontal",gap=6,cross="center")
    recolor(graft(ic,w),col); T(w,val,14,"Regular",col)
def bool_cell(p,yes):
    status_cell(p,"Yes" if yes else "No") if False else None
    w=F(p,"Status","horizontal",gap=6,cross="center")
    if yes: recolor(graft(258,w),C["ok"]); T(w,"Yes",14,"Regular",C["ok"])
    else: recolor(graft(288,w),C["stop"]); T(w,"No",14,"Regular",C["stop"])
PREFIX={"/servers":["web-frontend-01","db-primary","bastion"],"/images":["ubuntu-24.04","debian-12","cirros-0.6"],"/volumes":["db-data-01","web-root-02","logs-archive"],
 "/networks":["private-net","public","mgmt-net"],"/routers":["router-main","router-dmz","router-lab"],"/security-groups":["default","web-sg","db-sg"],
 "/keypairs":["ops-key","ci-deploy","alice-laptop"],"/flavors":["m1.small","m1.medium","m1.large"],"/snapshots":["db-data-snap-1120","web-root-snap","nightly-0101"],
 "/load-balancers":["web-lb","api-lb","internal-l4"],"/dns":["example.internal.","lab.cloudx.","svc.local."],"/containers":["nginx-edge","redis-cache","worker-1"],
 "/databases":["orders-pg","cache-mysql","analytics"],"/k8s-engine":["prod-cluster","staging","dev-k3s"],"/secrets":["db-password","tls-cert","api-token"],
 "/admin":["admin","demo","ops"],"/roles":["admin","member","reader"],"/xide":["alice-dev","ml-notebook","api-sandbox"]}
def sample(col,i,path,cellp):
    c=col.lower(); base=nav_href(path)
    if c in("","actions","manual scale"): button(cellp,"Delete" if c=="actions" else "View"); return
    if any(k in c for k in("state","status")) and "power" not in c:
        status_cell(cellp,STATUS_SETS.get(base,["ACTIVE","ACTIVE","DOWN"])[i]); return
    if any(k in c for k in("shared","external","enabled","bootable","multi-attach","dhcp","active")) and "admin" not in c:
        bool_cell(cellp,i!=1); return
    if c in("instance","server") or "instance name" in c:
        T(cellp,["web-frontend-01","db-primary","bastion"][i],14,"Regular",C["link"],deco="underline"); return
    if "name" in c or c in("name","zone","peer name","share","resource","event","environment name"):
        names=PREFIX.get(base,[f"{base.strip('/').split('-')[0]}-0{k+1}" for k in range(3)])
        T(cellp,names[i],14,"Regular",C["link"] if ("name" in c or c in("name","zone","share")) else C["body"],deco="underline" if ("name" in c or c=="name") else "none"); return
    v="—"
    if c=="metric": v=["cpu_util","memory.usage","network.incoming.bytes"][i]
    elif "invoice" in c: v=["INV-2026-0112","INV-2026-0111","INV-2026-0110"][i]
    elif "description" in c or "reason" in c or "message" in c or "error" in c: v=["Managed by CloudX","—","Created from console"][i]
    elif c in("users","projects","members","objects","rules","messages","nodes","subnets"): v=["3","12","0"][i]
    elif re.search(r"\bid\b|uuid|fingerprint|checksum",c): v=["3f2a9c1e-7b41","a91c04d2-55e0","c7e8b310-0f9a"][i]
    elif "floating" in c or "vip" in c or "neighbor" in c or "peer endpoint" in c: v=["203.0.113.24","203.0.113.31","203.0.113.47"][i]
    elif "mac" in c: v=["fa:16:3e:2b:91:0c","fa:16:3e:7d:14:aa","fa:16:3e:c0:55:19"][i]
    elif re.search(r"\bip\b",c) or "address" in c or "endpoint" in c or "gateway" in c and "network" not in c: v=["10.0.10.24","10.0.20.11","10.0.10.5"][i]
    elif "cidr" in c or "prefix" in c and "length" not in c or "subnet" in c: v=["10.0.10.0/24","10.0.20.0/24","192.168.50.0/24"][i]
    elif "size" in c or "disk" in c or "capacity" in c and "min" not in c: v=["20 GiB","100 GiB","8 GiB"][i]
    elif "memory" in c or "ram" in c: v=["4096 MB","8192 MB","2048 MB"][i]
    elif "vcpu" in c or "cpu" in c: v=["2","4","1"][i]
    elif re.search(r"\b(created|time|timestamp|launch|last|started|start|end|period|since|modified|retry|heartbeat|expires?)\b",c): v=["2026-11-20 09:14","2026-11-19 17:42","2026-11-18 08:03"][i]
    elif "description" in c or "reason" in c or "message" in c or "error" in c: v=["Managed by CloudX","—","Created from console"][i]
    elif "project" in c or "owner" in c: v=["admin","demo","ops"][i]
    elif "user" in c or "actor" in c: v=["alice","bob","admin"][i]
    elif "role" in c: v=["admin","member","reader"][i]
    elif "email" in c: v=["alice@cloudx.local","bob@cloudx.local","admin@cloudx.local"][i]
    elif "flavor" in c: v=["m1.small","m1.large","m1.tiny"][i]
    elif "image" in c: v=["ubuntu-24.04","debian-12","cirros-0.6"][i]
    elif "key pair" in c: v=["ops-key","ci-deploy","—"][i]
    elif "availability" in c or c=="az": v="nova"
    elif "visibility" in c: v=["private","public","private"][i]
    elif "backend" in c or "driver" in c: v=["LVM","CEPH","LVM"][i]
    elif "host" in c or "hypervisor" in c or "router" in c: v=["comp01","comp02","comp01"][i]
    elif "protocol" in c: v=["TCP","UDP","ICMP"][i]
    elif "port" in c: v=["443","80","22"][i]
    elif "type" in c: v=["standard","ssd","standard"][i]
    elif "engine" in c: v=["PostgreSQL 16","MySQL 8.0","PostgreSQL 16"][i]
    elif "algorithm" in c: v=["aes-256","sha256","aes-128"][i]
    elif any(k in c for k in("cost","amount","rate","price")): v=["$12.40","$3.15","$0.82"][i]
    elif any(k in c for k in("count","members","objects","messages","quantity","samples","users","projects","rules","waiting","claimed","attempts","nodes","ttl","serial","weight","vms","length","mtu","http","as","avg","min","max","value")): v=["3","12","0"][i]
    elif "policy" in c: v=["anti-affinity","affinity","soft-anti-affinity"][i]
    elif "pool" in c: v=["public","public","provider"][i]
    elif "task" in c: v="—"
    elif "power" in c: v=["Running","Running","Shutdown"][i]
    elif "target" in c or "mount" in c: v=["10.0.10.50:/share","10.0.10.51:/data","—"][i]
    else: v=["—","—","—"][i]
    T(cellp,v)
# ── shell ────────────────────────────────────────────────────────
def shell(p,name,path,x,with_shell=True):
    root=d.frame(p,name,"vertical",w=1440,h=900,x=x,y=0,fill=C["bg"],top=True)
    graft(3,root,h="fixed",v="fixed")
    body=F(root,"Body","horizontal",sh="fixed",w=1440)
    d.nodes[body]["child_layout"]=CL("fixed","hug")
    act=nav_href(path)
    nav=F(body,"Side navigation",pad=(20,0,20,0),fill="#161d26",stroke=C["track"],sides=(0,1,0,0),w=280,sh="fixed",sv="fill")
    d.nodes[nav]["child_layout"]["min_h"]=1320.0
    hdr=F(nav,"Header",pad=(0,24,16,24),sh="fill"); T(hdr,"CloudX Console",18,"Bold",C["head"])
    dash=F(nav,"Dashboard link",pad=(10,24,10,21),sh="fill",**({"fill":"#1b2633","stroke":C["link"],"sw":3,"sides":(0,0,0,3)} if act=="/" else {}))
    T(dash,"Dashboard",14,"Bold" if act=="/" else "Regular",C["link"] if act=="/" else C["body"])
    for sec,expanded,items in NAV:
        if sec=="Administration":
            dv=d.rect(nav,"Divider",279,1,C["track"],sh="fill")
        exp=expanded or SECTION_OF.get(act)==sec
        s=F(nav,sec,pad=(12,24,6,24),gap=8,sh="fill")
        h=F(s,"Section header","horizontal",gap=8,cross="center",sh="fill")
        graft(30 if exp else 95,h); T(h,sec,14,"Bold",C["head"])
        if exp:
            l=F(s,"Links",pad=(0,0,0,18),gap=8,sh="fill")
            for t,hh in items:
                on=hh==act
                T(l,t,14,"Bold" if on else "Regular",C["link"] if on else C["body"])
    content=F(body,"Content",pad=(16,40,40,40),gap=20,sh="fill")
    # breadcrumb
    crumbs=CRUMBS.get(path)
    if not crumbs:
        base=CRUMBS.get(nav_href(path),["CloudX"]); crumbs=base+[DETAIL.get(nav_href(path),"Details")]
    bc=F(content,"Breadcrumbs","horizontal",gap=8,cross="center")
    for i,c in enumerate(crumbs):
        last=i==len(crumbs)-1
        T(bc,c,14,"Regular",C["sec"] if last else C["link"],deco="none" if last else "underline")
        if not last: T(bc,"›",14,"Regular",C["sec"])
    return root,content
# ── generic page renderer ───────────────────────────────────────
def input_box(p,text,placeholder=False,select=False,area=False,w=None):
    b=F(p,"Select" if select else ("Textarea" if area else "Input"),"horizontal",pad=(6,12,6,12),gap=8,cross="min" if area else "center",main="spaceBetween",radius=8,fill=C["bg"],stroke=C["inp"],sh="fill" if not w else "fixed",w=w or 100,h=96 if area else 32)
    if area: d.nodes[b]["child_layout"]["sizing_v"]="fixed"
    T(b,text,14,"Italic" if placeholder else "Regular",C["stop"] if placeholder else C["body"])
    if select: recolor(graft(14,b),C["body"])
    return b
SELECTW=("type","format","network","pool","image","flavor","policy","visibility","backend","instance","router","engine","protocol","algorithm","profile","volume","key pair","groups","source","project","algorithm","zone","preset","timeout","mode")
FIELD_SAMPLE={"username":"admin","password":"••••••••","name":"my-resource","cidr":"10.0.10.0/24","gateway":"10.0.10.1","start":"10.0.10.10","end":"10.0.10.200","dns":"8.8.8.8, 1.1.1.1","size":"20","count":"1","vcpu":"2","memory":"4096","disk":"20","iops":"1000","throughput":"100","port":"80","username":"admin","password":"••••••••","project":"admin"}
def field(p,label,desc=None):
    f=F(p,"Form field / "+label,gap=4,sh="fill")
    T(f,label,14,"Bold",C["head"])
    if desc: T(f,desc,12,"Regular",C["sec"])
    l=label.lower()
    if "file" in l and "format" not in l:
        r=F(f,"File upload","horizontal",gap=12,cross="center"); button(r,"Choose file"); T(r,"No file chosen",14,"Regular",C["sec"]); return
    area=any(k in l for k in("content","script","user_data","values","description"))
    sel=any(k in l for k in SELECTW) and not area and not any(k in l for k in("name","count","size","cidr","port","address","gateway","iops","throughput","memory","vcpu","disk"))
    val=next((v for k,v in FIELD_SAMPLE.items() if k in l),None)
    if sel: input_box(f,"Choose "+label.split("(")[0].strip().lower(),placeholder=True,select=True)
    elif area: input_box(f,"",area=True)
    else: input_box(f,val or "Enter "+label.split("(")[0].strip().lower(),placeholder=val is None)
def kv_grid(p,labels,path):
    cols=4 if len(labels)>=4 else max(1,len(labels))
    g=F(p,"Key-value pairs","horizontal",gap=32,sh="fill")
    columns=[F(g,"Column",gap=16,sh="fill") for _ in range(cols)]
    for i,lab in enumerate(labels):
        pr=F(columns[i%cols],"Pair",gap=2,sh="fill")
        T(pr,lab,14,"Bold",C["head"])
        sample(lab,0,path,pr) if not re.search(r"name",lab,re.I) else T(pr,DETAIL.get(nav_href(path),"resource-01"))
def natw(c):
    l=c.lower(); w=len(c)*8.6+6
    if "name" in l: w=max(w,150)
    elif "state" in l or "status" in l: w=max(w,110)
    elif any(k in l for k in("created","time","launch","last","start","end","modified")): w=max(w,150)
    elif re.search(r"\bip\b|address|endpoint",l): w=max(w,110)
    elif re.search(r"\bid\b|uuid|fingerprint",l): w=max(w,120)
    elif "mac" in l: w=max(w,140)
    elif "description" in l: w=max(w,150)
    elif l in("","actions"): w=max(w,90)
    return max(w,70)
def table(p,cols,path,select=True,rows=3,pad_side=20):
    avail=1080-2*pad_side-(32 if select else 0)-16*(len(cols)-1)
    nat=[natw(c) for c in cols]; overflow=sum(nat)>avail
    hr=F(p,"Header row","horizontal",pad=(10,pad_side,10,pad_side),gap=16,stroke=C["track"],sides=(0,0,1,0),cross="center",sh="hug" if overflow else "fill")
    if select: F(hr,"Select col",w=16,h=16,sh="fixed")
    for c in cols:
        cell=F(hr,c or "Actions","horizontal",sh="fixed" if overflow else "fill",w=round(natw(c))); T(cell,c,14,"Bold",C["head"])
    for i in range(rows):
        r=F(p,"Row","horizontal",pad=(10,pad_side,10,pad_side),gap=16,cross="center",sh="hug" if overflow else "fill",**({"stroke":C["div"],"sides":(0,0,1,0)} if i<rows-1 else {}))
        if select: F(r,"Radio",w=16,h=16,sh="fixed",radius=8,stroke=C["inp"],sw=2 if i else 5,clip=False)
        for c in cols:
            cell=F(r,c or "Actions","horizontal",sh="fixed" if overflow else "fill",w=round(natw(c)),cross="center"); sample(c,i,path,cell)
def chart(p,width=1040,height=200,series=(8,8,8,10,10,12,12,10,14,14,14,13,15,15,16,16,15,16,16)):
    ch=d.frame(p,"Chart","",w=width,h=height,sh="fixed",sv="fixed"); d.nodes[ch].pop("layout",None)
    PL,PT,PB=34,6,26; pw,ph=width-PL,height-PT-PB; ymax=20
    for k in range(5):
        y=PT+ph*k/4; d.rect(ch,"Gridline",pw,1,C["track"] if k==4 else C["div"],x=PL,y=round(y),sh="fixed")
        d.nodes[d.text(ch,str(int(ymax*(4-k)/4)),12,"Regular",C["sec"],x=0,y=round(y)-8)]["child_layout"]["absolute"]=True
    pts=[(PL+pw*i/(len(series)-1),PT+ph-ph*v/ymax) for i,v in enumerate(series)]
    d.poly(ch,"Area",pts+[(PL+pw,PT+ph),(PL,PT+ph)],fill="#688ae840",closed=True)
    d.poly(ch,"Line",pts,stroke="#688ae8",sw=2)
    for k,lab in enumerate(["11:00","11:30","12:00","12:30","13:00","13:30","14:00"]):
        xx=PL+pw*k/6-(0 if k==0 else (32 if k==6 else 16))
        d.nodes[d.text(ch,lab,12,"Regular",C["sec"],x=round(xx),y=height-18)]["child_layout"]["absolute"]=True
def render(page,path,x,fp):
    file=page["file"]; blocks=[b for b in page["blocks"] if not (len(b)>1 and b[-1]=="modal")]
    title=None; desc=page.get("description")
    if page.get("kind")=="form": title=page["title"]
    h1=[b for b in blocks if b[0]=="h1"]
    if not title and h1: title=clean(h1[-1][1]); desc=desc or h1[-1][2] if len(h1[-1])>2 else desc
    if nav_href(path) in DETAIL and ":" in path or path.startswith("/console"): title=DETAIL[nav_href(path)] if not path.startswith("/console") else "Instance console"
    if not title: title=(CRUMBS.get(path) or [file[:-4]])[-1]
    root,content=shell(fp,f"{title} — {path}",path,x)
    # tabs window
    tabs=[i for i,b in enumerate(blocks) if b[0]=="tab"]
    tablabels=[clean(blocks[i][1].replace("(…)","").strip()) or blocks[i][1] for i in tabs]
    if len(tabs)>=1:
        cut_end=tabs[1] if len(tabs)>1 else len(blocks)
        pre=[b for b in blocks[:tabs[0]] if b[0]!="tabs"]; win=blocks[tabs[0]+1:cut_end]
    else: pre=blocks; win=[]
    # header actions: btns after last h1 before first content
    acts=[]; content_started=False; seen_h1=False
    first_content=next((i for i,b in enumerate(pre) if b[0] in("col","h2","field","kv","chart")),len(pre))
    for b in pre[:first_content]:
        if b[0]=="h1": seen_h1=True
        if b[0]=="btn" and seen_h1:
            lab=clean(b[1])
            if lab and lab not in [a for a,_ in acts]: acts.append((lab+(" ▾" if lab=="Actions" else ""),bool(PRIMARY.match(lab))))
    is_list=any(b[0]=="col" for b in pre[:first_content+1]) and page.get("kind")!="form"
    # page header
    ph=F(content,"Page header","horizontal",main="spaceBetween",cross="max",sh="fill")
    l=F(ph,"Title",gap=4,sh="fill"); r=F(l,"Title row","horizontal",gap=8,cross="center")
    T(r,title,28,"Bold",C["head"])
    if is_list: T(r,"(3)",28,"Regular",C["sec"])
    if desc and "…" not in desc[:3]: T(l,desc,14,"Regular",C["sec"])
    if acts or is_list:
        a=F(ph,"Actions","horizontal",gap=8,cross="center")
        if is_list: icon_button(a)
        for lab,prim in sorted(acts,key=lambda t:t[1]): button(a,lab,prim)
    def body_blocks(bl,parent,fallback="Details"):
        global box_sel
        cur=None; mode=None; buf=[]
        def flush():
            nonlocal cur,buf,mode
            if cur is None: return
            box,kind=cur
            if kind=="cols": table(box,buf,path,select=getattr(box_sel,"get",lambda k,dflt=None:dflt)(box,False))
            elif kind=="kv": kv_grid(box,buf,path)
            buf=[]
        i=0; container=None; skip=set(); has=set(); made=[]
        while i<len(bl):
            b=bl[i]; t=b[0]
            if i in skip: i+=1; continue
            if t=="col" and container is not None and container in has and (cur is None or cur[1]!="cols"):
                j=i
                while j<len(bl) and bl[j][0] in("col","btn"): j+=1
                if j<len(bl) and bl[j][0]=="h2":
                    flush(); cur=None; skip.add(j)
                    ttl=clean(bl[j][1]) or "Details"
                    container=card(parent,ttl,pad=(16,0,8,0),gap=12)
                    hw=F(container,"Header wrap",pad=(0,20,0,20),sh="fill"); h2header(hw,ttl,None,"(3)")
            if t=="h2":
                flush(); cur=None
                ttl=clean(b[1]) or b[1].split(">")[-1].strip(" }") or fallback
                if not WORD.match(ttl or "") or ttl.startswith(("Delete","Remove","Create")): ttl=fallback
                nxt=[x[0] for x in bl[i+1:i+4]]
                tbl=next((x for x in nxt if x!="btn"),None)=="col"
                container=card(parent,ttl,pad=(16,0,8,0) if tbl else (16,20,20,20),gap=12 if tbl else 16); made.append((container,ttl))
                hw=F(container,"Header wrap",pad=(0,20,0,20) if tbl else 0,sh="fill")
                # header buttons right after h2
                hb=[]
                for x in bl[i+1:i+4]:
                    if x[0]=="btn" and clean(x[1]): hb.append((clean(x[1]),bool(PRIMARY.match(clean(x[1])))))
                    elif x[0]!="btn": break
                box_sel[container]=any(re.match(r"(Delete|Remove|Start|Stop|Restore|Reset)",x[0]) for x in hb)
                h2header(hw,ttl,b[2] if len(b)>2 and b[2] and "…" not in b[2][:2] else None,"(3)" if tbl else None,hb[:3])
            elif t in("col","kv","field","chart"):
                if container is None:
                    if t=="col":
                        container=card(parent,"Table",pad=(12,0,8,0),gap=12); box_sel[container]=True
                        j=i
                        while j<len(bl) and bl[j][0] in("col","btn"): j+=1
                        if j<len(bl) and bl[j][0]=="h2" and clean(bl[j][1]) and any(x[0]=="col" for x in bl[j+1:]):
                            skip.add(j); hw=F(container,"Header wrap",pad=(0,20,0,20),sh="fill"); h2header(hw,clean(bl[j][1]),None,"(3)")
                        fb=F(container,"Filter bar","horizontal",pad=(0,20,0,20),gap=16,cross="center",main="spaceBetween",sh="fill")
                        s=F(fb,"Filter","horizontal",pad=(6,12,6,12),gap=8,cross="center",radius=8,fill=C["bg"],stroke=C["inp"],w=420,sh="fixed")
                        graft(9,s); T(s,"Find "+title.lower(),14,"Italic",C["stop"])
                        T(fb,"‹   1   ›",14,"Bold",C["sec"])
                    else: container=card(parent,"Container")
                has.add(container)
                kind={"col":"cols","kv":"kv"}.get(t)
                if kind:
                    if cur is None or cur[1]!=kind: flush(); cur=(container,kind)
                    if b[1] not in buf or kind=="kv": buf.append(b[1])
                elif t=="field": flush(); cur=None; field(container,b[1])
                elif t=="chart": flush(); cur=None; chart(container)
            elif t=="btn" and container is not None and cur and cur[1]=="cols":
                pass
            i+=1
        flush()
        for cn,ttl in made:
            if cn not in has:
                e=F(cn,"Empty state",gap=4,cross="center",pad=(8,0,8,0),sh="fill")
                T(e,"No "+ttl.lower(),14,"Bold",C["sec"]); T(e,"Items appear here once they are created.",14,"Regular",C["sec"])
    body_blocks(pre[first_content:] if pre else [],content)
    if tabs:
        tb=F(content,"Tabs",sh="fill",gap=16)
        bar=F(tb,"Tab bar","horizontal",gap=0,stroke=C["track"],sides=(0,0,1,0),sh="fill")
        for k,lab in enumerate(tablabels):
            tcell=F(bar,"Tab" + (" (active)" if k==0 else ""),"vertical",pad=(8,16,8,16),**({"stroke":C["link"],"sw":3,"sides":(0,0,3,0)} if k==0 else {}))
            T(tcell,lab or f"Tab {k+1}",14,"Bold",C["link"] if k==0 else C["body"])
        body_blocks(win,tb,tablabels[0] or "Details")
    if page.get("kind")!="form" and re.match(r"(Create|Launch|Upload|Allocate|Associate|Import)",title or "") and any(b[0]=="field" for b in blocks):
        page=dict(page,kind="form",submit=title)
    if page.get("kind")=="form":
        fa=F(content,"Form actions","horizontal",gap=8,main="max",sh="fill")
        b=F(fa,"Button / link","horizontal",pad=(5,20,5,20)); T(b,"Cancel",14,"Bold",C["link"])
        button(fa,page.get("submit") or "Submit",True)
    return root
box_sel={}
OVERRIDE={"SecurityGroupDetail.jsx":[["h1","web-sg",None],["btn","Back to security groups",False],
  ["h2","Security group details",None,False],["btn","SSH (22)",False],["btn","Web (80/443)",False],["btn","Ping (ICMP)",False],
  ["kv","Security group ID"],["kv","Name"],["kv","Description"],["kv","Inbound rules"],["kv","Outbound rules"],["kv","Project"],
  ["tabs"],["tab","Inbound rules"],["h2","Inbound rules",None,True],["col","Protocol"],["col","Port range"],["col","Ether type"],["col","Source"],["col","Actions"],
  ["h2","Add rule",None,False],["field","Protocol"],["field","Port range"],["field","Source"],["tab","Outbound rules"]]}
for k,v in OVERRIDE.items(): PAGES[k]=dict(PAGES[k],blocks=v)
# ── special pages ───────────────────────────────────────────────
def login(fp,x):
    root=d.frame(fp,"Sign in — /login","vertical",w=1440,h=900,x=x,y=0,fill=C["bg"],main="center",cross="center",top=True)
    d.nodes[root]["child_layout"]=CL("fixed","fixed")
    c=card(root,"Sign in card",gap=20,pad=(32,32,32,32)); d.nodes[c]["child_layout"]=CL("fixed","hug"); d.nodes[c]["width"]=420.0
    br=F(c,"Identity","horizontal",gap=10,cross="center"); lg=graft(5,br); T(br,"CloudX",22,"Bold",C["head"])
    h2header(c,"Sign in","Use your CloudX identity credentials")
    for f in("Username","Password","Project"): field(c,f)
    b=button(c,"Sign in",True); d.nodes[b]["child_layout"]=CL("fill","hug"); d.nodes[b]["layout"]["main_align"]="center"
    return root
def topology(fp,x):
    root,content=shell(fp,"Topology — /topology","/topology",x)
    ph=F(content,"Page header","horizontal",main="spaceBetween",cross="max",sh="fill")
    l=F(ph,"Title",gap=4,sh="fill"); T(l,"Network topology",28,"Bold",C["head"]); T(l,"Routers, networks and instances in the current project",14,"Regular",C["sec"])
    a=F(ph,"Actions","horizontal",gap=8); icon_button(a)
    row=F(content,"Canvas + inspector","horizontal",gap=20,sh="fill")
    cv=card(row,"Topology canvas",pad=(16,20,20,20))
    canvas=d.frame(cv,"Canvas","",w=600,h=520,sh="fill",sv="fixed",fill="#0b1016",radius=12); d.nodes[canvas].pop("layout",None)
    nodes=[("public",300,40,"#688ae8"),("router-main",300,170,"#2bb534"),("private-net",140,300,"#688ae8"),("mgmt-net",460,300,"#688ae8"),
           ("web-frontend-01",60,430,"#c6c6cd"),("db-primary",220,430,"#c6c6cd"),("bastion",460,430,"#c6c6cd")]
    links=[(0,1),(1,2),(1,3),(2,4),(2,5),(3,6)]
    for a_,b_ in links:
        x1,y1=nodes[a_][1]+60,nodes[a_][2]+18; x2,y2=nodes[b_][1]+60,nodes[b_][2]+18
        lx,ly=min(x1,x2),min(y1,y2)
        d.rect(canvas,"Link",max(2,abs(x2-x1)),2,C["track"],x=lx,y=y1) if y1==y2 else (d.rect(canvas,"Link",2,abs(y2-y1)//2,C["track"],x=x1,y=y1),d.rect(canvas,"Link",max(2,abs(x2-x1)),2,C["track"],x=lx,y=y1+abs(y2-y1)//2),d.rect(canvas,"Link",2,abs(y2-y1)//2,C["track"],x=x2,y=y1+abs(y2-y1)//2))
    for nm,nx,ny,col in nodes:
        n=d.frame(canvas,"Node / "+nm,"horizontal",w=120,h=36,x=nx,y=ny,pad=(0,10,0,10),gap=6,cross="center",main="center",fill=C["card"],stroke=col,sw=2,radius=18,sh="fixed",sv="fixed")
        d.nodes[n]["child_layout"]["absolute"]=True
        T(n,nm,12,"Bold",C["head"])
    ins=card(row,"Resource Inspector"); d.nodes[ins]["child_layout"]=CL("fixed","hug"); d.nodes[ins]["width"]=340.0
    h2header(ins,"Resource Inspector")
    for lab,val in [("Instance Name","web-frontend-01"),("Status","ACTIVE"),("Private IP Address","10.0.10.24"),("Floating IP","203.0.113.24"),("Flavor","m1.small"),("Hypervisor / Host","comp01"),("Instance ID","3f2a9c1e-7b41")]:
        pr=F(ins,"Pair",gap=2,sh="fill"); T(pr,lab,14,"Bold",C["head"])
        status_cell(pr,val) if lab=="Status" else T(pr,val)
    a=F(ins,"Actions","horizontal",gap=8); button(a,"Console"); button(a,"Instance details",True)
    return root
def console(fp,x):
    root,content=shell(fp,"Instance console — /console/:id","/console/:id",x)
    ph=F(content,"Page header","horizontal",main="spaceBetween",cross="max",sh="fill")
    l=F(ph,"Title",gap=4,sh="fill"); T(l,"Instance console",28,"Bold",C["head"]); T(l,"web-frontend-02 · noVNC",14,"Regular",C["sec"])
    a=F(ph,"Actions","horizontal",gap=8); button(a,"Back to instances"); button(a,"Reconnect"); button(a,"Full screen",True)
    c=card(content,"Session"); h2header(c,"Session"); kv_grid(c,["Instance","State","Endpoint"],"/servers")
    c=card(content,"Console",pad=(16,20,20,20)); h2header(c,"Console")
    scr=F(c,"noVNC frame",fill="#000000",sh="fill",h=600,pad=16,gap=4,radius=4); d.nodes[scr]["child_layout"]["sizing_v"]="fixed"
    for ln in ["Ubuntu 24.04.1 LTS web-frontend-02 ttyS0","","web-frontend-02 login: ubuntu","Password:","Welcome to Ubuntu 24.04.1 LTS (GNU/Linux 6.8.0-49-generic x86_64)","ubuntu@web-frontend-02:~$ _"]:
        T(scr,ln or " ",13,"Regular","#d1d5db")
    return root
# ── assemble ─────────────────────────────────────────────────────
GROUPS=[("00 Dashboard",["/"]),("01 Compute",[]),("02 Containers",[]),("03 Storage",[]),("04 Networking",[]),("05 Security",[]),("06 Observability & Cost",[]),("07 Administration",[]),("08 Sign in",["/login"])]
GI={g:i for i,(g,_) in enumerate(GROUPS)}
SECG={"Compute":"01 Compute","Containers":"02 Containers","Storage":"03 Storage","Networking":"04 Networking","Security":"05 Security","Observability & Cost":"06 Observability & Cost","Administration":"07 Administration"}
order={h:i for i,(_,_,items) in enumerate(NAV) for i2,(t,h) in enumerate(items)}
for path,file in routes:
    if path in("/","/login"): continue
    sec=SECTION_OF.get(nav_href(path))
    GROUPS[GI[SECG[sec]]][1].append(path)
ROUTEFILE=dict(routes)
only=sys.argv[1:] or None
count=0
for gname,paths in GROUPS:
    if only and not any(gname.startswith(o) for o in only): continue
    fp=d.page(gname[3:])
    x=0
    for path in paths:
        if path=="/":
            r=d.graft(SRCDOC,2,fp); d.nodes[r]["name"]="Dashboard — /"
        elif path=="/login": login(fp,x)
        elif path=="/topology": topology(fp,x)
        elif path.startswith("/console"): console(fp,x)
        else: render(PAGES[ROUTEFILE[path]],path,x,fp)
        x+=1600; count+=1
out=os.environ.get("OUT",os.path.join(HERE,"../cloudx-console.figcraft")); d.save(out); print("frames",count,"nodes",len(d.nodes),"->",out)
