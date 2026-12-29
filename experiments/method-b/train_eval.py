import argparse, hashlib, json, time, sys
from pathlib import Path
from collections import Counter
import joblib, numpy as np, requests
from sklearn.linear_model import SGDClassifier
from sklearn.metrics import accuracy_score, precision_score, recall_score, f1_score, roc_auc_score, confusion_matrix
MODEL="intfloat/multilingual-e5-small"; D=384; VERSION=1
def h(x): return hashlib.sha256(json.dumps(x,ensure_ascii=False,sort_keys=True).encode()).hexdigest()
def load(path):
 rows=[json.loads(s) for s in Path(path).read_text(encoding="utf-8").splitlines() if s.strip()]
 if not rows or len({str(x["id"]) for x in rows})!=len(rows): raise ValueError("empty dataset or duplicate IDs")
 for x in rows:
  if not x.get("query") or not isinstance(x.get("answerable"),bool) or not x.get("pages"): raise ValueError("invalid case "+str(x.get("id")))
  if x["answerable"] and not (x.get("accepted_answers") or x.get("expected_facts")): raise ValueError("missing gold label "+x["id"])
  if any(not p.get("body","").strip() for p in x["pages"]): raise ValueError("empty page body")
 return rows
def part(cid,seed):
 n=int(hashlib.sha256(f"{seed}:{cid}".encode()).hexdigest()[:8],16)%100
 return "test" if n<20 else ("cal" if n<30 else "train")
def body(p): return "\n".join(str(p.get(k,"")).strip() for k in ("title","description","body") if str(p.get(k,"")).strip())
def make_pairs(cases,which,seed,new=None):
 cs=[c for c in cases if part(str(c["id"]),seed)==which]; docs=[(str(c["id"]),body(p)) for c in cs for p in c["pages"]]; out=[]
 for q in cs:
  qid=str(q["id"])
  for did,e in docs:
   if new is not None and qid not in new and did not in new: continue
   out.append((qid,did,str(q["query"]),e,int(bool(q["answerable"]) and qid==did)))
 return out
def key(k,s): return ("query: " if k=="q" else "passage: ")+s.strip()
def embed(rows,url,cache):
 texts=list(dict.fromkeys(t for row in rows for t in (key("q",row[2]),key("p",row[3])) if t not in cache))
 for i in range(0,len(texts),32):
  batch=texts[i:i+32]; r=requests.post(url.rstrip("/")+"/embed",json={"inputs":batch,"truncate":True},timeout=120); r.raise_for_status()
  if len(r.json())!=len(batch): raise ValueError("embedding batch mismatch")
  for t,v in zip(batch,r.json()):
   a=np.asarray(v,dtype=np.float32)
   if a.shape!=(D,) or not np.isfinite(a).all(): raise ValueError("invalid embedding")
   cache[t]=a.tolist()
def xy(rows,cache):
 X=[]; y=[]
 for qid,did,q,e,label in rows:
  a=np.asarray(cache[key("q",q)],dtype=np.float32); b=np.asarray(cache[key("p",e)],dtype=np.float32)
  na=np.linalg.norm(a); nb=np.linalg.norm(b); cos=float(np.dot(a,b)/(na*nb)) if na and nb else 0.
  X.append(np.r_[a,b,np.abs(a-b),a*b,cos]); y.append(label)
 return np.asarray(X,dtype=np.float32).reshape(-1,4*D+1),np.asarray(y,dtype=np.int64)
def score(y,s,t):
 p=(s>=t).astype(int); tn,fp,fn,tp=confusion_matrix(y,p,labels=[0,1]).ravel()
 return {"n":len(y),"positive":int(y.sum()),"precision":float(precision_score(y,p,zero_division=0)) if len(y) else 0.,
 "recall":float(recall_score(y,p,zero_division=0)) if len(y) else 0.,"f1":float(f1_score(y,p,zero_division=0)) if len(y) else 0.,
 "accuracy":float(accuracy_score(y,p)) if len(y) else 0.,"roc_auc":float(roc_auc_score(y,s)) if len(set(y.tolist()))==2 else None,
 "confusion":{"tn":int(tn),"fp":int(fp),"fn":int(fn),"tp":int(tp)}}
def choose(y,s,target):
 if len(set(y.tolist()))<2:return .5
 opts=[]
 for t in sorted(set([0.,1.000001]+s.tolist())):
  p=(s>=t).astype(int); pr=precision_score(y,p,zero_division=0); re=recall_score(y,p,zero_division=0)
  if p.sum() and pr>=target:opts.append((re,pr,t))
 return float(max(opts)[2]) if opts else 1.000001
def main():
 ap=argparse.ArgumentParser()
 ap.add_argument("--dataset",default="queries/direct-answer.jsonl"); ap.add_argument("--embedding-url",default="http://127.0.0.1:8081")
 ap.add_argument("--checkpoint-in",default=""); ap.add_argument("--checkpoint-out",default="artifacts/method-b-checkpoint.joblib")
 ap.add_argument("--report-dir",default="report"); ap.add_argument("--epochs",type=int,default=8); ap.add_argument("--seed",type=int,default=20261229); ap.add_argument("--target-precision",type=float,default=.9)
 a=ap.parse_args()
 if a.epochs<1 or not .5<=a.target_precision<1: raise ValueError("invalid epochs or target precision")
 cs=load(a.dataset); fps={str(c["id"]):h(c) for c in cs}; counts={k:sum(part(str(c["id"]),a.seed)==k for c in cs) for k in ("train","cal","test")}
 if not counts["train"]:raise ValueError("no training cases")
 old=set(); cache={}; resumed=False
 if a.checkpoint_in:
  st=joblib.load(a.checkpoint_in)
  if st["version"]!=VERSION or st["model_id"]!=MODEL or st["seed"]!=a.seed:raise ValueError("checkpoint configuration mismatch")
  if not set(st["fingerprints"]).issubset(fps): raise ValueError("append-only violation: existing cases were removed")
  for cid,fp in st["fingerprints"].items():
   if fps[cid]!=fp:raise ValueError("append-only violation: modified case "+cid)
  model=st["model"];cache=st["cache"];old=set(st["trained_ids"]);resumed=True
 else:model=SGDClassifier(loss="log_loss",alpha=.0001,penalty="l2",random_state=a.seed,average=True)
 trainids={str(c["id"]) for c in cs if part(str(c["id"]),a.seed)=="train"};new=trainids-old if resumed else trainids
 tr=make_pairs(cs,"train",a.seed,new if resumed else None); seen=make_pairs(cs,"train",a.seed);cal=make_pairs(cs,"cal",a.seed);test=make_pairs(cs,"test",a.seed)
 embed(tr+cal+test,""+a.embedding_url,cache);X,y=xy(tr,cache);started=time.time()
 if len(y):
  cnt=Counter(y.tolist());w=np.asarray([len(y)/(2*cnt[int(v)]) for v in y]);rng=np.random.default_rng(a.seed)
  for ep in range(a.epochs):
   ix=rng.permutation(len(y));model.partial_fit(X[ix],y[ix],classes=np.array([0,1]) if not resumed and ep==0 else None,sample_weight=w[ix])
 elapsed=time.time()-started
 Xs,ys=xy(seen,cache);Xc,yc=xy(cal,cache);Xt,yt=xy(test,cache)
 ps=model.predict_proba(Xs)[:,1] if len(ys) else np.array([]);pc=model.predict_proba(Xc)[:,1] if len(yc) else np.array([]);pt=model.predict_proba(Xt)[:,1] if len(yt) else np.array([])
 th=choose(yc,pc,a.target_precision);bth=choose(yc,Xc[:,-1] if len(yc) else np.array([]),a.target_precision)
 state={"version":VERSION,"model_id":MODEL,"seed":a.seed,"model":model,"cache":cache,"trained_ids":sorted(old|new),"fingerprints":fps}
 cp=Path(a.checkpoint_out);cp.parent.mkdir(parents=True,exist_ok=True);joblib.dump(state,cp,compress=3)
 report={"metadata":{"model":MODEL,"dimension":D,"classifier_parameters":int(model.coef_.size+model.intercept_.size),"cases":len(cs),"split_cases":counts,
 "new_training_cases":len(new),"new_training_pairs":len(tr),"trained_case_total":len(state["trained_ids"]),"epochs":a.epochs if len(tr) else 0,
 "training_seconds":round(elapsed,3),"threshold":th,"target_precision":a.target_precision,"resumed":resumed,
 "dataset_sha256":hashlib.sha256(Path(a.dataset).read_bytes()).hexdigest(),
 "warning":"Small synthetic fixtures only; this does not prove production Persian generalization."},
 "method_b":{"seen_train":score(ys,ps,th),"calibration":score(yc,pc,th),"unseen_holdout":score(yt,pt,th)},
 "e5_cosine_baseline":{"seen_train":score(ys,Xs[:,-1] if len(ys) else np.array([]),bth),"calibration":score(yc,Xc[:,-1] if len(yc) else np.array([]),bth),"unseen_holdout":score(yt,Xt[:,-1] if len(yt) else np.array([]),bth)}}
 out=Path(a.report_dir);out.mkdir(parents=True,exist_ok=True);(out/"method-b-report.json").write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding="utf-8")
 lines=["# Method B report",f"Splits: {counts}",f"New training pairs: {len(tr)}",f"Trained cases: {len(state['trained_ids'])}",f"Threshold: {th:.5f}",f"Training seconds: {elapsed:.2f}","","> Synthetic fixture set only; not a production quality claim.",""]
 for title,k in [("Method B","method_b"),("E5 cosine baseline","e5_cosine_baseline")]:
  lines += ["## "+title]
  for name,v in report[k].items():lines += [f"### {name}",f"n={v['n']} precision={v['precision']:.4f} recall={v['recall']:.4f} f1={v['f1']:.4f} auc={v['roc_auc']} confusion={v['confusion']}",""]
 (out/"method-b-summary.md").write_text("\n".join(lines),encoding="utf-8");print(json.dumps(report,ensure_ascii=False,indent=2))
if __name__=="__main__":
 try:main()
 except Exception as e:print("ERROR:",e,file=sys.stderr);raise
