import re, json, os, sys
SRC=sys.argv[1]
def strlit(s):
    s=s.strip()
    m=re.match(r"""^(['"`])(.*)\1$""",s,re.S)
    if m: v=m.group(2)
    else: v=s
    v=re.sub(r"\$\{[^}]*\}","…",v)
    return v
def clean_jsx_text(t):
    t=re.sub(r"\{[^{}]*\}","",t)
    return re.sub(r"\s+"," ",t).strip()
def extract(path):
    src=open(path).read()
    out={"file":os.path.basename(path),"blocks":[]}
    B=out["blocks"]
    # FormPage title
    m=re.search(r"<FormPage\b(.*?)>",src,re.S)
    if m:
        a=m.group(1)
        g=lambda k:(re.search(k+r"""=(?:\{)?(['"`])(.*?)\1""",a,re.S) or [None,None,None])[2]
        out.update(kind="form",title=g("title"),description=g("description"),submit=g("submitText"))
    events=[]
    # h1 headers
    for m in re.finditer(r"<Header\b([^>]*?variant=\"h1\"[^>]*?)>(.*?)</Header>",src,re.S):
        a,body=m.group(1),m.group(2)
        # body may contain nested actions; title is text after last '>' of attrs
        title=clean_jsx_text(re.sub(r"<[^>]+>","",body.split("\n")[-1] if "\n" in body else body))
        if not title: title=clean_jsx_text(re.sub(r"<.*?>","",body,flags=re.S))[-60:]
        d=re.search(r"""description=(?:\{)?(['"`])(.*?)\1""",a,re.S)
        events.append((m.start(),"h1",title,strlit(d.group(1)+d.group(2)+d.group(1)) if d else None))
    for m in re.finditer(r"<Header\b([^>]*?)variant=\"h2\"([^>]*?)>(.*?)</Header>",src,re.S):
        body=m.group(3); t=clean_jsx_text(re.sub(r"<[^>]*>","",body))
        d=re.search(r"""description=(?:\{)?(['"`])(.*?)\1""",m.group(1)+m.group(2),re.S)
        cnt="counter" in (m.group(1)+m.group(2))
        events.append((m.start(),"h2",t[-200:],strlit(d.group(1)+d.group(2)+d.group(1)) if d else None,cnt))
    for m in re.finditer(r"""header:\s*(['"`])(.*?)\1""",src):
        events.append((m.start(),"col",strlit(m.group(1)+m.group(2)+m.group(1))))
    for m in re.finditer(r"""<FormField\b[^>]*?label=(?:\{)?(['"`])(.*?)\1""",src,re.S):
        events.append((m.start(),"field",strlit(m.group(1)+m.group(2)+m.group(1))))
    for m in re.finditer(r"""\{\s*label:\s*(['"`])([^'"`\n]*?)\1\s*,\s*value:(?!\s*['"]|\s*\w+\s*\})""",src):
        events.append((m.start(),"kv",strlit(m.group(1)+m.group(2)+m.group(1))))
    for m in re.finditer(r"""id:\s*['"][\w-]+['"]\s*,\s*\n?\s*label:\s*(['"`])(.*?)\1""",src):
        lab=strlit(m.group(1)+m.group(2)+m.group(1))
        # tab if 'content' appears shortly after
        if "content" in src[m.end():m.end()+200]: events.append((m.start(),"tab",lab))
    for m in re.finditer(r"""<Button\b([^>]*)>([^<{]+)</Button>""",src):
        events.append((m.start(),"btn",m.group(2).strip(),'variant="primary"' in m.group(1)))
    for m in re.finditer(r"""<ButtonDropdown\b(.*?)</ButtonDropdown>""",src,re.S):
        inner=re.sub(r"\s+"," ",m.group(1).split(">")[-1]).strip() or "Actions"
        events.append((m.start(),"btn",inner if re.match(r"^[A-Za-z ]+$",inner) else "Actions",False))
    for m in re.finditer(r"""<Box variant="awsui-key-label">([^<{]+)</Box>""",src):
        events.append((m.start(),"kv",m.group(1).strip()))
    for m in re.finditer(r"""<div><Header variant="h3">([^<{]+)</Header>|<div>\s*<Header variant="h3">([^<{]+)</Header>|<Val label="([^"]+)">""",src):
        events.append((m.start(),"kv",(m.group(1) or m.group(2) or m.group(3)).strip()))
    for m in re.finditer(r"""<Tabs\b""",src): events.append((m.start(),"tabs"))
    for m in re.finditer(r"""<(AreaChart|LineChart|BarChart|PieChart|MixedLineBarChart)\b""",src): events.append((m.start(),"chart",m.group(1)))
    for m in re.finditer(r"""<Modal\b""",src): events.append((m.start(),"modal"))
    for m in re.finditer(r"""<\/Modal>""",src): events.append((m.start(),"endmodal"))
    events.sort()
    inmodal=0
    for e in events:
        if e[1]=="modal": inmodal+=1; continue
        if e[1]=="endmodal": inmodal=max(0,inmodal-1); continue
        B.append(list(e[1:])+(["modal"] if inmodal else []))
    return out
res=[extract(os.path.join(SRC,f)) for f in sorted(os.listdir(SRC)) if f.endswith(".jsx")]
json.dump(res,open(os.path.join(os.path.dirname(os.path.abspath(__file__)),"pages.json"),"w"),indent=0)
for r in res:
    bl=[b for b in r["blocks"] if not (len(b)>1 and b[-1]=="modal")]
    print("==",r["file"],r.get("title") or "", "|", " ".join(f"{b[0]}:{b[1]}" if len(b)>1 else b[0] for b in bl)[:600])
