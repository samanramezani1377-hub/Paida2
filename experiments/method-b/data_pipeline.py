#!/usr/bin/env python3
"""Independent Method B data preparation. Unjudged candidates always remain null."""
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
 with Path(path).open(encoding="utf-8") as handle:
  for no,line in enumerate(handle,1):
   parts=line.rstrip("\r\n").split("\t")
   if len(parts)<n:raise ValueError(f"{path}:{no}: expected {n} columns")
   yield parts
def import_miracl(a):
 import gzip
 qs={r[0]:r[1] for r in tsv(a.queries,2)}
 rel=defaultdict(dict)
 with Path(a.qrels).open(encoding="utf-8") as handle:
  for no,line in enumerate(handle,1):
   parts=line.split()
   if len(parts)<4:raise ValueError(f"{a.qrels}:{no}: invalid TREC qrels row")
   qid,docid,score=parts[0],parts[2],int(parts[3])
   if score not in (0,1):raise ValueError(f"unexpected MIRACL relevance {score}; expected 0 or 1")
   rel[qid][docid]=score
 needed={d for judged in rel.values() for d in judged}
 docs={}
 opener=gzip.open if str(a.corpus).endswith(".gz") else open
 with opener(a.corpus,"rt",encoding="utf-8") as handle:
  for no,line in enumerate(handle,1):
   if not line.strip():continue
   if line.lstrip().startswith("{"):
    item=json.loads(line);did=str(item.get("docid") or item.get("doc_id") or "")
    body=" ".join(x for x in (str(item.get("title","")).strip(),str(item.get("text","")).strip()) if x)
   else:
    parts=line.rstrip("\r\n").split("\t")
    if len(parts)<2:raise ValueError(f"{a.corpus}:{no}: invalid corpus row")
    did=parts[0];body=" ".join(x for x in parts[1:] if x.strip())
   if did in needed:docs[did]=body
   if len(docs)==len(needed):break
 missing=needed-set(docs)
 if missing:raise ValueError(f"MIRACL corpus missing {len(missing)} qrels passages")
 rows=[]
 for qid,q in qs.items():
  candidates=[{"doc_id":d,"text":docs[d],"label":score,"label_source":"gold","evidence_spans":[]} for d,score in sorted(rel.get(qid,{}).items())]
  row={"query_id":"miracl-fa-"+str(a.split or "unspecified")+"-"+qid,"query":q,"source":{"dataset":"MIRACL","dataset_version":a.version,"license":a.license,"source_url":a.source_url},"candidates":candidates}
  if a.split:row["split"]=a.split
  rows.append(row)
 write_jsonl(a.output,rows)
 print(json.dumps({"queries":len(rows),"positive_pairs":sum(c["label"]==1 for q in rows for c in q["candidates"]),"explicit_negative_pairs":sum(c["label"]==0 for q in rows for c in q["candidates"]),"unjudged_documents_used_as_negative":0},ensure_ascii=False))
def import_pquad(a):
 import hashlib
 raw=json.loads(Path(a.input).read_text(encoding="utf-8"));rows=[];corpus={}
 def visit(node,inherited_title=""):
  if isinstance(node,dict):
   title=str(node.get("title") or inherited_title)
   context=node.get("context") or node.get("paragraph") or ""
   doc_id=None
   if context:
    doc_id="pquad-"+hashlib.sha256((title+"\0"+context).encode("utf-8")).hexdigest()[:24]
    corpus[doc_id]={"doc_id":doc_id,"title":title,"text":context}
   qas=node.get("qas",node.get("questions",[]))
   if isinstance(qas,list):
    for qa in qas:
     qid="pquad-"+str(qa.get("id") or f"generated-{len(rows)+1}");query=qa.get("question") or qa.get("query")
     if not query:continue
     answers=qa.get("answers") or [];impossible=bool(qa.get("is_impossible",False))
     valid=[str(x.get("text","")).strip() for x in answers if isinstance(x,dict) and str(x.get("text","")).strip() and ((isinstance(x.get("answer_start"),int) and context[x["answer_start"]:x["answer_start"]+len(str(x["text"]).strip())]==str(x["text"]).strip()) or str(x["text"]).strip() in context)]
     candidates=[]
     if doc_id:
      label=1 if valid and not impossible else 0 if impossible else None
      candidates.append({"doc_id":doc_id,"text":context,"label":label,"label_source":"gold" if label is not None else "unjudged","evidence_spans":valid if label==1 else []})
     row={"query_id":qid,"query":str(query),"source":{"dataset":"PQuAD","dataset_version":str(raw.get("version","unknown")),"license":a.license,"source_url":a.source_url},"candidates":candidates}
     if a.split:row["split"]=a.split
     rows.append(row)
   for value in node.values():
    if isinstance(value,(dict,list)):visit(value,title)
  elif isinstance(node,list):
   for value in node:visit(value,inherited_title)
 visit(raw)
 ids=[str(x["query_id"]) for x in rows]
 if len(ids)!=len(set(ids)):raise ValueError("PQuAD duplicate question IDs; inspect the source schema before import")
 if not rows:raise ValueError("no SQuAD-style question/context records found; inspect this PQuAD snapshot schema")
 write_jsonl(a.output,rows)
 if a.corpus_output:write_jsonl(a.corpus_output,corpus.values())
 print(json.dumps({"queries":len(rows),"corpus_documents":len(corpus),"split":a.split or "hash-assigned","answerable_positive":sum(c.get("label")==1 for q in rows for c in q["candidates"]),"unanswerable_negative":sum(c.get("label")==0 for q in rows for c in q["candidates"]),"note":"Positive labels require answer text found verbatim in context."},ensure_ascii=False))
def embed(texts,url):
 out=[]
 for i in range(0,len(texts),32):
  batch=texts[i:i+32];r=requests.post(url.rstrip("/")+"/embed",json={"inputs":batch,"truncate":True},timeout=180);r.raise_for_status()
  if len(r.json())!=len(batch):raise ValueError("embedding count mismatch")
  out.extend(r.json())
 return out
def iter_corpus(path):
 with Path(path).open(encoding="utf-8") as handle:
  for line_no,line in enumerate(handle,1):
   if not line.strip():continue
   if line.lstrip().startswith("{"):
    x=json.loads(line);did=str(x["doc_id"]);text=str(x["text"])
   else:
    cols=line.rstrip("\r\n").split("\t")
    if len(cols)<2:raise ValueError(f"invalid corpus row {line_no}")
    did=cols[0];text=" ".join(z for z in cols[1:] if z.strip())
   if text.strip():yield did,text
def mine(a):
 import numpy as np,heapq
 rows=read_jsonl(a.dataset)
 if not rows:raise ValueError("empty query dataset")
 qvec=np.asarray(embed(["query: "+q["query"] for q in rows],a.embedding_url),dtype=np.float32)
 qvec/=np.maximum(np.linalg.norm(qvec,axis=1,keepdims=True),1e-12)
 heaps=[[] for _ in rows];known=[{str(c["doc_id"]) for c in q.get("candidates",[])} for q in rows]
 chunk=[];seen=0;added=0;batch_size=256
 def consume(items):
  nonlocal seen
  texts=["passage: "+x[1] for x in items]
  matrix=np.asarray(embed(texts,a.embedding_url),dtype=np.float32)
  matrix/=np.maximum(np.linalg.norm(matrix,axis=1,keepdims=True),1e-12)
  scores=qvec@matrix.T
  for qi in range(len(rows)):
   heap=heaps[qi]
   for di,(did,body) in enumerate(items):
    if did in known[qi]:continue
    value=float(scores[qi,di]);entry=(value,did,body)
    if len(heap)<a.top_k:heapq.heappush(heap,entry)
    elif value>heap[0][0]:heapq.heapreplace(heap,entry)
  seen+=len(items)
 for did,body in iter_corpus(a.corpus):
  chunk.append((did,body))
  if len(chunk)>=batch_size:consume(chunk);chunk=[]
 if chunk:consume(chunk)
 for qi,q in enumerate(rows):
  additions=sorted(heaps[qi],reverse=True)
  for value,did,body in additions:
   q.setdefault("candidates",[]).append({"doc_id":did,"text":body,"label":None,"label_source":"unjudged","mining":{"method":"multilingual-e5-small","cosine":value},"evidence_spans":[]});added+=1
 write_jsonl(a.output,rows)
 print(json.dumps({"queries":len(rows),"corpus_documents_scanned":seen,"unjudged_hard_candidates_added":added,"labels_auto_created":0,"embedding_batch_size":batch_size},ensure_ascii=False))
def export_queue(a):
 rows=read_jsonl(a.dataset);items=[]
 for q in rows:
  for c in q.get("candidates",[]):
   if c.get("label") is not None:continue
   weak=c.get("weak_suggestion",{});signals=weak.get("signals",{})
   items.append({"query_id":q["query_id"],"query":q["query"],"doc_id":c["doc_id"],"text":c["text"],
    "label":"","evidence":"","annotator":"","notes":"","weak_suggestion":weak.get("label","ABSTAIN"),
    "priority":float(weak.get("priority",1.0))})
 items.sort(key=lambda x:(-x["priority"],x["query_id"],x["doc_id"]))
 p=Path(a.output);p.parent.mkdir(parents=True,exist_ok=True)
 with p.open("w",encoding="utf-8-sig",newline="") as f:
  w=csv.DictWriter(f,fieldnames=["query_id","query","doc_id","text","label","evidence","annotator","notes","weak_suggestion","priority"]);w.writeheader();w.writerows(items)
 print(json.dumps({"annotation_queue":str(p),"items":len(items),"selection":"uncertainty/disagreement-first; no auto labels"}))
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
   evidence=[z.strip() for z in (x.get("evidence") or "").split("||") if z.strip()]
   if v=="1" and not evidence:raise ValueError(f"positive requires evidence: {k}")
   c.update(label=int(v),label_source="human",annotator=(x.get("annotator") or "").strip(),annotation_notes=(x.get("notes") or "").strip(),evidence_spans=evidence);n+=1
 write_jsonl(a.output,rows);print(json.dumps({"human_labels_applied":n}))
def weak(a):
 rows=read_jsonl(a.dataset);n=0
 for q in rows:
  qt=set(q["query"].casefold().split())
  for c in q.get("candidates",[]):
   if c.get("label") is not None:continue
   dt=set(c["text"].casefold().split());overlap=len(qt&dt)/max(1,len(qt));cos=float(c.get("mining",{}).get("cosine",0))
   lexical_vote=1 if overlap>=a.lexical else (-1 if overlap<=a.lexical/4 else 0)
   semantic_vote=1 if cos>=a.semantic else (-1 if cos<=a.low else 0)
   votes=[v for v in (lexical_vote,semantic_vote) if v]
   if len(votes)==2 and votes[0]==votes[1]:suggestion="REVIEW_POSITIVE" if votes[0]>0 else "REVIEW_NEGATIVE"
   else:suggestion="ABSTAIN"
   uncertainty=max(0.,1.-abs(cos-.5)*2)
   disagreement=1.0 if len(votes)==2 and votes[0]!=votes[1] else 0.0
   priority=uncertainty+disagreement
   c["weak_suggestion"]={"label":suggestion,"signals":{"lexical_coverage":overlap,"e5_cosine":cos,"lexical_vote":lexical_vote,"semantic_vote":semantic_vote},"priority":priority,"warning":"Review hint only. Not a gold label; human adjudication required."};n+=1
 write_jsonl(a.output,rows);print(json.dumps({"suggestions":n,"gold_labels_created":0,"policy":"independent abstaining signals; disagreements prioritized"}))
def main():
 p=argparse.ArgumentParser();s=p.add_subparsers(dest="cmd",required=True)
 x=s.add_parser("import-miracl");x.add_argument("--queries",required=True);x.add_argument("--corpus",required=True);x.add_argument("--qrels",required=True);x.add_argument("--license",required=True);x.add_argument("--source-url",default="https://github.com/project-miracl/miracl");x.add_argument("--version",default="unspecified");x.add_argument("--split",choices=["train","validation","test"],default="");x.add_argument("--output",required=True);x.set_defaults(fn=import_miracl)
 x=s.add_parser("import-pquad");x.add_argument("--input",required=True);x.add_argument("--license",required=True);x.add_argument("--source-url",default="https://github.com/AUT-NLP/PQuAD");x.add_argument("--split",choices=["train","validation","test"],default="");x.add_argument("--corpus-output",default="");x.add_argument("--output",required=True);x.set_defaults(fn=import_pquad)
 x=s.add_parser("mine");x.add_argument("--dataset",required=True);x.add_argument("--corpus",required=True);x.add_argument("--output",required=True);x.add_argument("--embedding-url",default="http://127.0.0.1:8081");x.add_argument("--top-k",type=int,default=8);x.set_defaults(fn=mine)
 x=s.add_parser("export-queue");x.add_argument("--dataset",required=True);x.add_argument("--output",required=True);x.set_defaults(fn=export_queue)
 x=s.add_parser("apply-labels");x.add_argument("--dataset",required=True);x.add_argument("--labels",required=True);x.add_argument("--output",required=True);x.set_defaults(fn=apply_labels)
 x=s.add_parser("weak-suggestions");x.add_argument("--dataset",required=True);x.add_argument("--output",required=True);x.add_argument("--lexical",type=float,default=.25);x.add_argument("--semantic",type=float,default=.65);x.add_argument("--low",type=float,default=.25);x.set_defaults(fn=weak)
 a=p.parse_args()
 if getattr(a,"top_k",1)<1:p.error("--top-k must be positive")
 a.fn(a)
if __name__=="__main__":main()
