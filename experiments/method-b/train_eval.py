import argparse,hashlib,json,sys
from pathlib import Path
from collections import Counter,defaultdict
import joblib,numpy as np,requests
from sklearn.linear_model import SGDClassifier
from sklearn.metrics import precision_score,recall_score,f1_score,accuracy_score,roc_auc_score,confusion_matrix
MODEL="intfloat/multilingual-e5-small";DIM=384;VERSION=2
def split_for(qid,seed):
 n=int(hashlib.sha256(f"{seed}:{qid}".encode()).hexdigest()[:8],16)%100
 return "test" if n<20 else ("validation" if n<30 else "train")
def load(path):
 rows=[]
 for no,line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(),1):
  if not line.strip():continue
  q=json.loads(line)
  if not q.get("query_id") or not q.get("query") or not isinstance(q.get("candidates"),list):raise ValueError(f"invalid line {no}")
  if len({str(c.get("doc_id")) for c in q["candidates"]})!=len(q["candidates"]):raise ValueError("duplicate candidate")
  for c in q["candidates"]:
   if not c.get("doc_id") or not str(c.get("text","")).strip():raise ValueError("candidate missing id/text")
   if c.get("label") not in (None,0,1):raise ValueError("label must be null/0/1")
   if c.get("label") is not None and c.get("label_source") not in ("gold","human"):raise ValueError("weak labels forbidden")
   if c.get("label")==1 and c.get("label_source")=="human" and not c.get("evidence_spans"):raise ValueError("human positive requires evidence")
  rows.append(q)
 if not rows or len({str(q["query_id"]) for q in rows})!=len(rows):raise ValueError("empty or duplicate queries")
 return rows
def embed(texts,url,cache):
 todo=list(dict.fromkeys(t for t in texts if t not in cache))
 for i in range(0,len(todo),32):
  batch=todo[i:i+32];r=requests.post(url.rstrip("/")+"/embed",json={"inputs":batch,"truncate":True},timeout=180);r.raise_for_status()
  if len(r.json())!=len(batch):raise ValueError("embedding count mismatch")
  for t,v in zip(batch,r.json()):
   a=np.asarray(v,dtype=np.float32)
   if a.shape!=(DIM,) or not np.isfinite(a).all():raise ValueError("invalid embedding")
   cache[t]=a.tolist()
def features(pairs,cache):
 X=[];y=[];meta=[]
 for q,c in pairs:
  a=np.asarray(cache["query: "+q["query"]],dtype=np.float32);b=np.asarray(cache["passage: "+c["text"]],dtype=np.float32)
  na=np.linalg.norm(a);nb=np.linalg.norm(b);cos=float(a@b/(na*nb)) if na and nb else 0.
  X.append(np.r_[a,b,np.abs(a-b),a*b,cos]);y.append(int(c["label"]));meta.append((str(q["query_id"]),str(c["doc_id"])))
 return np.asarray(X,dtype=np.float32).reshape(-1,4*DIM+1),np.asarray(y,dtype=np.int64),meta
def pair_metrics(y,s,t):
 p=(s>=t).astype(int);tn,fp,fn,tp=confusion_matrix(y,p,labels=[0,1]).ravel()
 return {"pairs":len(y),"precision":float(precision_score(y,p,zero_division=0)),"recall":float(recall_score(y,p,zero_division=0)),"f1":float(f1_score(y,p,zero_division=0)),"accuracy":float(accuracy_score(y,p)),"auc":float(roc_auc_score(y,s)) if len(set(y.tolist()))==2 else None,"confusion":{"tn":int(tn),"fp":int(fp),"fn":int(fn),"tp":int(tp)}}
def ranking(rows,meta,scores,cut):
 byq=defaultdict(list)
 for (qid,did),v in zip(meta,scores):byq[qid].append((did,float(v)))
 truth={str(q["query_id"]):{str(c["doc_id"]) for c in q["candidates"] if c.get("label")==1} for q in rows};rr=[];nd=[];rec=[];un=[]
 for qid,items in byq.items():
  items.sort(key=lambda z:z[1],reverse=True);rel=truth[qid]
  if not rel:un.append(any(v>=cut for _,v in items));continue
  first=0;dcg=0.;hits=0
  for rank,(did,_) in enumerate(items,1):
   if did in rel:
    hits+=1;dcg+=1/np.log2(rank+1)
    if not first:first=rank
  ideal=sum(1/np.log2(i+1) for i in range(1,min(len(rel),len(items))+1))
  rr.append(1/first if first else 0);nd.append(dcg/ideal if ideal else 0);rec.append(hits/len(rel))
 return {"queries_with_relevant":len(rr),"mrr":float(np.mean(rr)) if rr else 0.,"ndcg":float(np.mean(nd)) if nd else 0.,"recall":float(np.mean(rec)) if rec else 0.,"unanswerable_queries":len(un),"false_accept_rate":float(np.mean(un)) if un else None}
def choose(y,s,target):
 if len(set(y.tolist()))<2:return 1.000001
 opts=[]
 for t in sorted(set([0.,1.000001]+s.tolist())):
  p=(s>=t).astype(int);pr=precision_score(y,p,zero_division=0);re=recall_score(y,p,zero_division=0)
  if p.sum() and pr>=target:opts.append((re,pr,t))
 return float(max(opts)[2]) if opts else 1.000001
def main():
 ap=argparse.ArgumentParser();ap.add_argument("--dataset",required=True);ap.add_argument("--embedding-url",default="http://127.0.0.1:8081");ap.add_argument("--checkpoint-in",default="");ap.add_argument("--checkpoint-out",default="artifacts/method-b-checkpoint.joblib");ap.add_argument("--report-dir",default="report");ap.add_argument("--epochs",type=int,default=8);ap.add_argument("--seed",type=int,default=20261229);ap.add_argument("--target-precision",type=float,default=.9);ap.add_argument("--replay-fraction",type=float,default=.25);a=ap.parse_args()
 if a.epochs<1 or not .5<=a.target_precision<1 or not 0<=a.replay_fraction<=1:raise ValueError("invalid configuration")
 qs=load(a.dataset)
 for q in qs:q.setdefault("split",split_for(str(q["query_id"]),a.seed))
 groups={s:[q for q in qs if q["split"]==s] for s in ("train","validation","test")}
 pairs={s:[(q,c) for q in groups[s] for c in q["candidates"] if c.get("label") in (0,1)] for s in groups}
 if any(not pairs[s] for s in pairs):raise ValueError("each split needs explicitly judged pairs")
 if len({c["label"] for _,c in pairs["train"]})<2:raise ValueError("train requires positive and negative")
 fps={str(q["query_id"]):hashlib.sha256(json.dumps(q,ensure_ascii=False,sort_keys=True).encode()).hexdigest() for q in qs}
 cache={};old=set();resumed=False
 if a.checkpoint_in:
  st=joblib.load(a.checkpoint_in)
  if st.get("version")!=VERSION or st.get("model")!=MODEL or st.get("seed")!=a.seed:raise ValueError("checkpoint config mismatch")
  if not set(st["fingerprints"]).issubset(fps):raise ValueError("old query removed")
  for k,v in st["fingerprints"].items():
   if fps[k]!=v:raise ValueError("old query changed: "+k)
  clf=st["classifier"];cache=st["cache"];old=set(st["trained"]);resumed=True
 else:clf=SGDClassifier(loss="log_loss",alpha=.0001,random_state=a.seed,average=True)
 new={str(q["query_id"]) for q in groups["train"]}-old
 fresh=[x for x in pairs["train"] if not resumed or str(x[0]["query_id"]) in new];replay=[]
 if resumed and old and a.replay_fraction:
  prev=[x for x in pairs["train"] if str(x[0]["query_id"]) in old];prev.sort(key=lambda x:hashlib.sha256((str(x[0]["query_id"])+str(x[1]["doc_id"])).encode()).hexdigest());replay=prev[:max(1,int(len(prev)*a.replay_fraction))]
 train=fresh+replay
 if not train:raise ValueError("no new training queries; refusing no-op resume")
 allp=train+pairs["validation"]+pairs["test"];embed([t for q,c in allp for t in ("query: "+q["query"],"passage: "+c["text"])],a.embedding_url,cache)
 X,y,_=features(train,cache);cnt=Counter(y.tolist());w=np.asarray([len(y)/(2*cnt[int(v)]) for v in y]);rng=np.random.default_rng(a.seed)
 for ep in range(a.epochs):
  ix=rng.permutation(len(y));clf.partial_fit(X[ix],y[ix],classes=np.array([0,1]) if not resumed and ep==0 else None,sample_weight=w[ix])
 ev={}
 for s in groups:
  ex,ey,meta=features(pairs[s],cache);ev[s]=(ey,meta,clf.predict_proba(ex)[:,1],ex[:,-1])
 cut=choose(ev["validation"][0],ev["validation"][2],a.target_precision);base_cut=choose(ev["validation"][0],ev["validation"][3],a.target_precision)
 report={"metadata":{"model":MODEL,"embedding_dimension":DIM,"classifier_parameters":int(clf.coef_.size+clf.intercept_.size),"feature_dimension":1537,"queries":{s:len(groups[s]) for s in groups},"judged_pairs":{s:len(pairs[s]) for s in groups},"new_training_queries":len(new),"new_training_pairs":len(fresh),"replay_pairs":len(replay),"epochs":a.epochs,"threshold":cut,"e5_cosine_threshold":base_cut,"target_precision":a.target_precision,"resumed":resumed,"small_validation_warning":len(groups["validation"])<100,"dataset_sha256":hashlib.sha256(Path(a.dataset).read_bytes()).hexdigest(),"warning":"Only gold/human labels train; generalization requires large independent data."}}
 for s in ev:
  ey,meta,sc,cos=ev[s];report[s]={"method_b":{"pair":pair_metrics(ey,sc,cut),"ranking":ranking(groups[s],meta,sc,cut)},"e5_cosine_baseline":{"pair":pair_metrics(ey,cos,base_cut),"ranking":ranking(groups[s],meta,cos,base_cut)}}
 out=Path(a.report_dir);out.mkdir(parents=True,exist_ok=True);cp=Path(a.checkpoint_out);cp.parent.mkdir(parents=True,exist_ok=True)
 joblib.dump({"version":VERSION,"model":MODEL,"seed":a.seed,"classifier":clf,"cache":cache,"trained":sorted(old|new),"fingerprints":fps},cp,compress=3)
 (out/"method-b-report.json").write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding="utf-8")
 (out/"method-b-summary.md").write_text("# Method B report\n"+json.dumps(report,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
 print(json.dumps(report,ensure_ascii=False,indent=2))
if __name__=="__main__":
 try:main()
 except Exception as e:print("ERROR:",e,file=sys.stderr);raise
