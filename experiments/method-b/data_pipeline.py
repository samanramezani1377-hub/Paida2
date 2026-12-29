#!/usr/bin/env python3
"""Independent Method B data preparation. Unknown judgments stay unknown."""
import argparse,csv,json
from pathlib import Path
from collections import defaultdict
import requests

def read_jsonl(path):
    return [json.loads(x) for x in Path(path).read_text(encoding="utf-8").splitlines() if x.strip()]
def write_jsonl(path,rows):
    p=Path(path);p.parent.mkdir(parents=True,exist_ok=True)
    p.write_text("".join(json.dumps(x,ensure_ascii=False)+"\n" for x in rows),encoding="utf-8")
def tsv(path,n):
    for line_no,line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(),1):
        p=line.split("\t")
        if len(p)<n: raise ValueError(f"{path}:{line_no}: expected {n} columns")
        yield p
def import_miracl(a):
    qs={r[0]:r[1] for r in tsv(a.queries,2)}; docs={r[0]:r[1] for r in tsv(a.corpus,2)}
    rel=defaultdict(set)
    for r in tsv(a.qrels,4):
        if int(r[3])>0: rel[r[0]].add(r[2])
    rows=[]
    for qid,q in qs.items():
        candidates=[{"doc_id":d,"text":docs[d],"label":1,"label_source":"gold","evidence_spans":[]} for d in sorted(rel[qid]) if d in docs]
        rows.append({"query_id":qid,"query":q,"split":"","source":{"dataset":"MIRACL","license":a.license,"source_url":a.source_url},"candidates":candidates})
    write_jsonl(a.output,rows)
    print(json.dumps({"queries":len(rows),"positive_pairs":sum(len(x["candidates"]) for x in rows),"policy":"Unjudged documents are not negatives."},ensure_ascii=False))
def embed(texts,url):
    out=[]
    for i in range(0,len(texts),32):
        batch=texts[i:i+32];r=requests.post(url.rstrip("/")+"/embed",json={"inputs":batch,"truncate":True},timeout=180);r.raise_for_status()
        if len(r.json())!=len(batch):raise ValueError("embedding count mismatch")
        out.extend(r.json())
    return out
def mine(a):
    import numpy as np
    rows=read_jsonl(a.dataset); docs={}
    for x in read_jsonl(a.corpus):
        did=str(x["doc_id"]);txt=str(x["text"]).strip()
        if txt: docs[did]=txt
    if not docs:raise ValueError("empty corpus")
    ids=list(docs); mat=np.asarray(embed(["passage: "+docs[x] for x in ids],a.embedding_url),dtype=np.float32)
    mat/=np.maximum(np.linalg.norm(mat,axis=1,keepdims=True),1e-12)
    added=0
    for q in rows:
        v=np.asarray(embed(["query: "+q["query"]],a.embedding_url)[0],dtype=np.float32);v/=max(float(np.linalg.norm(v)),1e-12)
        scores=mat@v;known={str(c["doc_id"]):c for c in q.get("candidates",[])}
        positives={k for k,c in known.items() if c.get("label")==1};n=0
        for ix in np.argsort(-scores):
            did=ids[int(ix)]
            if did in known or did in positives:continue
            known[did]={"doc_id":did,"text":docs[did],"label":None,"label_source":"unjudged","mining":{"method":"multilingual-e5-small","cosine":float(scores[ix])},"evidence_spans":[]}
            n+=1;added+=1
            if n>=a.top_k:break
        q["candidates"]=list(known.values())
    write_jsonl(a.output,rows)
    print(json.dumps({"queries":len(rows),"unjudged_hard_candidates_added":added,"labels_auto_created":0}))
def export_queue(a):
    rows=read_jsonl(a.dataset);p=Path(a.output);p.parent.mkdir(parents=True,exist_ok=True)
    with p.open("w",encoding="utf-8-sig",newline="") as f:
        w=csv.DictWriter(f,fieldnames=["query_id","query","doc_id","text","label","evidence","annotator","notes"]);w.writeheader()
        for q in rows:
            for c in q.get("candidates",[]):
                if c.get("label") is None:w.writerow({"query_id":q["query_id"],"query":q["query"],"doc_id":c["doc_id"],"text":c["text"],"label":"","evidence":"","annotator":"","notes":""})
    print(f"Annotation queue: {p}")
def apply_labels(a):
    rows=read_jsonl(a.dataset);lookup={(str(q["query_id"]),str(c["doc_id"])):c for q in rows for c in q.get("candidates",[])};n=0
    with Path(a.labels).open(encoding="utf-8-sig",newline="") as f:
        for x in csv.DictReader(f):
            v=(x.get("label") or "").strip()
            if not v:continue
            if v not in ("0","1"):raise ValueError("label must be 0, 1 or blank")
            k=(str(x["query_id"]),str(x["doc_id"]))
            if k not in lookup:raise ValueError(f"unknown pair: {k}")
            c=lookup[k]
            if c.get("label_source")=="gold" and c.get("label")!=int(v):raise ValueError(f"human/gold conflict: {k}")
            if v=="1" and not (x.get("evidence") or "").strip():raise ValueError(f"positive requires evidence: {k}")
            c.update(label=int(v),label_source="human",annotator=(x.get("annotator") or "").strip(),annotation_notes=(x.get("notes") or "").strip(),evidence_spans=[z.strip() for z in (x.get("evidence") or "").split("||") if z.strip()]);n+=1
    write_jsonl(a.output,rows);print(json.dumps({"human_labels_applied":n}))
def weak(a):
    rows=read_jsonl(a.dataset);n=0
    for q in rows:
        qt=set(q["query"].casefold().split())
        for c in q.get("candidates",[]):
            if c.get("label") is not None:continue
            dt=set(c["text"].casefold().split());overlap=len(qt&dt)/max(1,len(qt));cos=float(c.get("mining",{}).get("cosine",0))
            suggestion="ABSTAIN"
            if overlap>=a.lexical and cos>=a.semantic:suggestion="REVIEW_POSITIVE"
            elif cos<a.low:suggestion="REVIEW_NEGATIVE"
            c["weak_suggestion"]={"label":suggestion,"signals":{"lexical_coverage":overlap,"e5_cosine":cos},"warning":"Not a gold label; human review required."};n+=1
    write_jsonl(a.output,rows);print(json.dumps({"suggestions":n,"gold_labels_created":0}))
def main():
    p=argparse.ArgumentParser();s=p.add_subparsers(dest="cmd",required=True)
    x=s.add_parser("import-miracl");x.add_argument("--queries",required=True);x.add_argument("--corpus",required=True);x.add_argument("--qrels",required=True);x.add_argument("--license",required=True);x.add_argument("--source-url",default="https://github.com/project-miracl/miracl");x.add_argument("--output",required=True);x.set_defaults(fn=import_miracl)
    x=s.add_parser("mine");x.add_argument("--dataset",required=True);x.add_argument("--corpus",required=True);x.add_argument("--output",required=True);x.add_argument("--embedding-url",default="http://127.0.0.1:8081");x.add_argument("--top-k",type=int,default=8);x.set_defaults(fn=mine)
    x=s.add_parser("export-queue");x.add_argument("--dataset",required=True);x.add_argument("--output",required=True);x.set_defaults(fn=export_queue)
    x=s.add_parser("apply-labels");x.add_argument("--dataset",required=True);x.add_argument("--labels",required=True);x.add_argument("--output",required=True);x.set_defaults(fn=apply_labels)
    x=s.add_parser("weak-suggestions");x.add_argument("--dataset",required=True);x.add_argument("--output",required=True);x.add_argument("--lexical",type=float,default=.25);x.add_argument("--semantic",type=float,default=.65);x.add_argument("--low",type=float,default=.25);x.set_defaults(fn=weak)
    a=p.parse_args()
    if getattr(a,"top_k",1)<1:p.error("--top-k must be positive")
    a.fn(a)
if __name__=="__main__":main()
