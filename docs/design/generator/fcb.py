"""Tiny builder for FigCraft document.json nodes."""
import json, zipfile, re
def rgba(h):
    h=h.lstrip('#'); a=int(h[6:8],16)/255 if len(h)==8 else 1.0
    return {"r":int(h[0:2],16)/255,"g":int(h[2:4],16)/255,"b":int(h[4:6],16)/255,"a":a}
def paint(h): return {"type":"solid","color":rgba(h),"opacity":1.0,"visible":True,"blend":"normal"}
def CL(h="hug",v="hug",absolute=False):
    return {"sizing_h":h,"sizing_v":v,"absolute":absolute,"min_w":None,"max_w":None,"min_h":None,"max_h":None,"grid_column":None,"grid_row":None,"grid_column_span":0,"grid_row_span":0}
def LAYOUT(mode,gap=0,pad=(0,0,0,0),main="min",cross="min"):
    if isinstance(pad,(int,float)): pad=(pad,)*4
    return {"mode":mode,"wrap":False,"gap":float(gap),"cross_gap":10.0,"padding":[float(p) for p in pad],"main_align":main,"cross_align":cross,"content_align":"auto","grid_columns":2,"grid_rows":2,"column_tracks":[],"row_tracks":[],"strokes_included":True,"reverse_z":False}
def STROKE(w=1,sides=None,align="inside"):
    return {"weight":float(w),"align":align,"sides":[float(s) for s in sides] if sides else None,"cap_start":"none","cap_end":"none","join":"miter","miter_limit":4.0,"dashes":[]}
class Doc:
    def __init__(s,name,next_id=1):
        s.nodes={}; s.pages=[]; s.nid=next_id; s.name=name
    def _new(s,node,parent):
        i=s.nid; s.nid+=1; node["id"]=i
        if parent is not None:
            node["parent"]=parent; s.nodes[parent].setdefault("children",[]).append(i)
        s.nodes[i]=node; return i
    def page(s,name,bg="#1e1e1e"):
        i=s._new({"name":name,"type":"page","background":rgba(bg),"flows":[],"prototype":{"device":"None","background":rgba(bg),"rotation":"portrait"},"children":[],"width":0.0,"height":0.0},None)
        s.pages.append(i); return i
    def frame(s,parent,name,layout=None,w=100,h=100,x=0,y=0,fill=None,stroke=None,sw=1,sides=None,radius=None,clip=True,sh="hug",sv="hug",gap=0,pad=0,main="min",cross="min",top=False):
        n={"name":name,"type":"frame","children":[],"transform":[1.0,0.0,0.0,1.0,float(x),float(y)],"width":float(w),"height":float(h),"clip":clip}
        if fill: n["fills"]=[paint(fill)]
        if stroke: n["strokes"]=[paint(stroke)]; n["stroke"]=STROKE(sw,sides)
        if radius is not None: n["corners"]={"radii":[float(radius)]*4 if not isinstance(radius,list) else [float(r) for r in radius],"smoothing":0.0}
        if layout: n["layout"]=LAYOUT(layout,gap,pad,main,cross)
        n["child_layout"]=CL(sh,sv) if not top else CL("fixed","hug")
        return s._new(n,parent)
    def text(s,parent,chars,size=14,style="Regular",color="#c6c6cd",x=0,y=0,deco="none",sh="hug",w=None,name=None):
        est=w or max(4,round(len(chars)*size*0.56))
        n={"name":name or chars[:40],"type":"text","characters":chars,"style":{"font_family":"Open Sans","font_style":style,"font_size":float(size),"line_height":{"unit":"auto"},"letter_spacing":{"unit":"percent","value":0.0},"decoration":deco,"case":"original","fills":None,"link":None},
           "blend":"normal","transform":[1.0,0.0,0.0,1.0,float(x),float(y)],"width":1.0,"height":1.0,"fills":[paint(color)],"child_layout":CL(sh,"hug")}
        return s._new(n,parent)
    def rect(s,parent,name,w,h,fill,x=0,y=0,radius=None,sh="fixed"):
        n={"name":name,"type":"rectangle","blend":"normal","transform":[1.0,0.0,0.0,1.0,float(x),float(y)],"width":float(w),"height":float(h),"fills":[paint(fill)],"child_layout":CL(sh,"fixed")}
        if radius is not None: n["corners"]={"radii":[float(radius)]*4,"smoothing":0.0}
        return s._new(n,parent)
    def poly(s,parent,name,pts,x=0,y=0,stroke=None,fill=None,sw=2,closed=False):
        xs=[p[0] for p in pts]; ys=[p[1] for p in pts]; mx,my=min(xs),min(ys)
        verts=[{"x":float(px-mx),"y":float(py-my),"radius":0.0} for px,py in pts]
        segs=[{"a":i,"b":i+1,"ta":[0.0,0.0],"tb":[0.0,0.0]} for i in range(len(pts)-1)]
        if closed: segs.append({"a":len(pts)-1,"b":0,"ta":[0.0,0.0],"tb":[0.0,0.0]})
        n={"name":name,"type":"vector","network":{"vertices":verts,"segments":segs,"regions":[{"loops":[list(range(len(segs)))],"winding":"nonZero"}] if closed else []},
           "blend":"normal","transform":[1.0,0.0,0.0,1.0,float(x+mx),float(y+my)],"width":float(max(xs)-mx),"height":float(max(ys)-my),"child_layout":CL("fixed","fixed",True)}
        if fill: n["fills"]=[paint(fill)]
        if stroke: n["strokes"]=[paint(stroke)]; n["stroke"]=STROKE(sw,None,"center")
        return s._new(n,parent)
    def graft(s,src_nodes,src_id,parent,remap=None):
        """deep-copy subtree from another document's nodes dict"""
        remap={} if remap is None else remap
        def cp(sid,par):
            n=json.loads(json.dumps(src_nodes[str(sid)])); kids=n.pop("children",None); n.pop("parent",None); n.pop("id",None)
            i=s._new(n,par); remap[sid]=i
            if kids is not None: s.nodes[i]["children"]=[]; [cp(k,i) for k in kids]
            return i
        return cp(src_id,parent)
    def save(s,path):
        d={"format":"figcraft","version":1,"imageIndex":[],"name":s.name,"pages":s.pages,"nodes":{str(k):v for k,v in s.nodes.items()},"next_id":s.nid,"styles":[],"variables":{"collections":[],"variables":[]},"current_page":s.pages[0],"document_colors":[],"comments":[]}
        with zipfile.ZipFile(path,"w",zipfile.ZIP_DEFLATED) as z: z.writestr("document.json",json.dumps(d))
