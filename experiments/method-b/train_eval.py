import argparse,hashlib,json,os,signal,sys,time
from pathlib import Path
from collections import Counter,defaultdict
import joblib,numpy as np,requests
from sklearn.linear_model import SGDClassifier
from sklearn.metrics import precision_score,recall_score,f1_score,accuracy_score,roc_auc_score,confusion_matrix

MODEL="intfloat/multilingual-e5-small"
DIM=384
VERSION=3
STOP_REQUESTED=False
STOP_REASON=""
class PauseTraining(Exception):
 pass

def request_stop(signum,frame):
 global STOP_REQUESTED,STOP_REASON
 STOP_REQUESTED=True
 STOP_REASON=f"signal_{signum}"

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
  if q.get("split") not in (None,"train","validation","test"):raise ValueError("invalid query split")
  for c in q["candidates"]:
   if not c.get("doc_id") or not str(c.get("text","")).strip():raise ValueError("candidate missing id/text")
   if c.get("label") not in (None,0,1):raise ValueError("label must be null/0/1")
   if c.get("label") is not None and c.get("label_source") not in ("gold","human","synthetic"):raise ValueError("unsupported label source")
   if c.get("label_source")=="synthetic" and q.get("split")!="train":raise ValueError("synthetic labels are allowed only in the training split")
   if c.get("label")==1 and c.get("label_source")=="human" and not c.get("evidence_spans"):raise ValueError("human positive requires evidence")
  rows.append(q)
 if not rows or len({str(q["query_id"]) for q in rows})!=len(rows):raise ValueError("empty or duplicate queries")
 return rows

def embed(texts,url,cache,on_batch=None):
 todo=list(dict.fromkeys(t for t in texts if t not in cache))
 batches=(len(todo)+31)//32
 for i in range(0,len(todo),32):
  batch=todo[i:i+32]
  r=requests.post(url.rstrip("/")+"/embed",json={"inputs":batch,"truncate":True},timeout=180);r.raise_for_status()
  vectors=r.json()
  if len(vectors)!=len(batch):raise ValueError("embedding count mismatch")
  for t,v in zip(batch,vectors):
   a=np.asarray(v,dtype=np.float32)
   if a.shape!=(DIM,) or not np.isfinite(a).all():raise ValueError("invalid embedding")
   cache[t]=a
  if on_batch:on_batch(min(i//32+1,batches),batches)
  if STOP_REQUESTED:raise PauseTraining()

def embedding_pairs(pairs,train_pairs,evaluate_only):
 # A restored classifier needs only validation/test features for evaluation.
 # Training pairs are embedded only when the classifier will actually be fitted.
 if evaluate_only:return pairs["validation"]+pairs["test"]
 return train_pairs+pairs["validation"]+pairs["test"]

def maybe_checkpoint(evaluate_only,checkpoint_fn,phase,status):
 # Evaluation is read-only: never replace a reusable training checkpoint with
 # evaluation metadata (which would reset epoch/resume bookkeeping).
 if not evaluate_only:
  checkpoint_fn(phase,status)

def features(pairs,cache):
 X=np.empty((len(pairs),4*DIM+1),dtype=np.float32);y=np.empty(len(pairs),dtype=np.int64);meta=[]
 for i,(q,c) in enumerate(pairs):
  a=np.asarray(cache["query: "+q["query"]],dtype=np.float32);b=np.asarray(cache["passage: "+c["text"]],dtype=np.float32)
  na=np.linalg.norm(a);nb=np.linalg.norm(b);cos=float(a@b/(na*nb)) if na and nb else 0.
  X[i,:DIM]=a;X[i,DIM:2*DIM]=b;X[i,2*DIM:3*DIM]=np.abs(a-b);X[i,3*DIM:4*DIM]=a*b;X[i,-1]=cos
  y[i]=int(c["label"]);meta.append((str(q["query_id"]),str(c["doc_id"])))
 return X,y,meta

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

def ranking_subset(rows,meta,scores):
 # PQuAD has one candidate per query, so its MRR/nDCG are trivially perfect; keep it out of ranking.
 kept=[q for q in rows if q.get("source",{}).get("dataset")!="PQuAD"]
 ids={str(q["query_id"]) for q in kept}
 keep=[i for i,(qid,_) in enumerate(meta) if qid in ids]
 return kept,[meta[i] for i in keep],[scores[i] for i in keep]

def choose(y,s,target):
 if len(set(y.tolist()))<2:return 1.000001
 opts=[]
 for t in sorted(set([0.,1.000001]+s.tolist())):
  p=(s>=t).astype(int);pr=precision_score(y,p,zero_division=0);re=recall_score(y,p,zero_division=0)
  if p.sum() and pr>=target:opts.append((re,pr,t))
 return float(max(opts)[2]) if opts else 1.000001

def atomic_checkpoint(path,state):
 path=Path(path);path.parent.mkdir(parents=True,exist_ok=True);tmp=path.with_suffix(path.suffix+".tmp")
 joblib.dump(state,tmp,compress=3)
 with tmp.open("rb+") as handle:os.fsync(handle.fileno())
 os.replace(tmp,path)

def query_fingerprints(rows,ignore_split=False):
 result={}
 for q in rows:
  canonical=dict(q)
  if ignore_split:
   canonical.pop("split",None)
  result[str(q["query_id"])]=hashlib.sha256(json.dumps(canonical,ensure_ascii=False,sort_keys=True).encode()).hexdigest()
 return result

def validate_evaluation_checkpoint(st,data_sha,fingerprints):
 if st.get("phase")!="complete" or not st.get("fitted"):
  raise ValueError("evaluation-only requires a completed, fitted checkpoint")
 if st.get("data_sha256")!=data_sha or st.get("fingerprints")!=fingerprints:
  raise ValueError("evaluation-only checkpoint does not match the selected dataset")

def validate_legacy_evaluation_checkpoint(st,legacy_data_sha,legacy_fingerprints,legacy_content_fingerprints,current_content_fingerprints):
 if st.get("phase")!="complete" or not st.get("fitted"):
  raise ValueError("legacy evaluation requires a completed, fitted checkpoint")
 if st.get("data_sha256")!=legacy_data_sha or st.get("fingerprints")!=legacy_fingerprints:
  raise ValueError("legacy dataset artifact does not match the checkpoint provenance")
 if current_content_fingerprints != legacy_content_fingerprints:
  raise ValueError("new dataset content differs from the legacy dataset; only split-field changes are allowed")

def completed_checkpoint_epochs(st):
 """Return valid completed epochs for a fitted checkpoint, or None if missing/invalid."""
 value=st.get("completed_epochs")
 if isinstance(value,bool) or not isinstance(value,int) or value < 1:
  return None
 return value

def write_report(report_dir,report):
 out=Path(report_dir);out.mkdir(parents=True,exist_ok=True)
 (out/"method-b-report.json").write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding="utf-8")
 (out/"method-b-summary.md").write_text("# Method B report\n\n"+json.dumps(report,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")

def main():
 global STOP_REQUESTED
 signal.signal(signal.SIGINT,request_stop)
 signal.signal(signal.SIGTERM,request_stop)
 ap=argparse.ArgumentParser()
 ap.add_argument("--dataset",required=True);ap.add_argument("--embedding-url",default="http://127.0.0.1:8081")
 ap.add_argument("--checkpoint-in",default="");ap.add_argument("--checkpoint-out",default="artifacts/method-b-checkpoint.joblib")
 ap.add_argument("--evaluate-only",action="store_true",help="evaluate an existing completed checkpoint without fitting")
 ap.add_argument("--legacy-dataset",default="",help="original dataset artifact used to verify a legacy checkpoint before split-only migration")
 ap.add_argument("--report-dir",default="report");ap.add_argument("--epochs",type=int,default=8)
 ap.add_argument("--seed",type=int,default=20261229);ap.add_argument("--target-precision",type=float,default=.9)
 ap.add_argument("--replay-fraction",type=float,default=.25);ap.add_argument("--time-budget-seconds",type=int,default=0)
 ap.add_argument("--checkpoint-every-batches",type=int,default=100)
 a=ap.parse_args()
 if a.epochs<1 or not .5<=a.target_precision<1 or not 0<=a.replay_fraction<=1 or a.time_budget_seconds<0 or a.checkpoint_every_batches<1:raise ValueError("invalid configuration")
 started=time.monotonic();deadline=started+a.time_budget_seconds if a.time_budget_seconds else None
 def budget_expired():
  global STOP_REASON
  if STOP_REQUESTED:return True
  if deadline and time.monotonic()>=deadline:
   STOP_REASON="time_budget";return True
  return False
 qs=load(a.dataset)
 for q in qs:q.setdefault("split",split_for(str(q["query_id"]),a.seed))
 groups={s:[q for q in qs if q["split"]==s] for s in ("train","validation","test")}
 pairs={s:[(q,c) for q in groups[s] for c in q["candidates"] if c.get("label") in (0,1)] for s in groups}
 if any(not pairs[s] for s in pairs):raise ValueError("each split needs explicitly judged pairs")
 if len({c["label"] for _,c in pairs["train"]})<2:raise ValueError("train requires positive and negative")
 fps=query_fingerprints(qs)
 data_sha=hashlib.sha256(Path(a.dataset).read_bytes()).hexdigest()
 legacy_fps=None;legacy_data_sha=None
 if a.legacy_dataset:
  if not a.evaluate_only:raise ValueError("--legacy-dataset is valid only with --evaluate-only")
  legacy_rows=load(a.legacy_dataset)
  legacy_fps=query_fingerprints(legacy_rows)
  legacy_data_sha=hashlib.sha256(Path(a.legacy_dataset).read_bytes()).hexdigest()
  if query_fingerprints(legacy_rows,ignore_split=True)!=query_fingerprints(qs,ignore_split=True):
   raise ValueError("legacy and current datasets differ beyond query split assignments")
 elif a.evaluate_only and not a.checkpoint_in:
  raise ValueError("--evaluate-only requires --checkpoint-in")
 plan=hashlib.sha256(json.dumps({"data_sha":data_sha,"seed":a.seed,"replay_fraction":a.replay_fraction},sort_keys=True).encode()).hexdigest()
 cache={};base_trained=set();new=set();resumed=False;same_run=False;completed_epochs=0;fitted=False
 training_updates=0;epochs_this_run=0;starting_checkpoint_phase=None;resume_kind="fresh_training"
 source_checkpoint_completed_epochs=None;checkpoint_epoch_metadata_incomplete=False
 clf=SGDClassifier(loss="log_loss",alpha=.0001,random_state=a.seed,average=True);rng=np.random.default_rng(a.seed);deployment_threshold=None
 if a.evaluate_only and not a.checkpoint_in:raise ValueError("--evaluate-only requires --checkpoint-in")
 if a.checkpoint_in:
  st=joblib.load(a.checkpoint_in)
  if st.get("version")!=VERSION or st.get("model")!=MODEL or st.get("seed")!=a.seed:raise ValueError("checkpoint config mismatch")
  if a.evaluate_only and a.legacy_dataset:
   validate_legacy_evaluation_checkpoint(st,legacy_data_sha,legacy_fps,query_fingerprints(legacy_rows,ignore_split=True),query_fingerprints(qs,ignore_split=True))
  else:
   if not set(st["fingerprints"]).issubset(fps):raise ValueError("old query removed")
   for k,v in st["fingerprints"].items():
    if fps[k]!=v:raise ValueError("old query changed: "+k)
  clf=st["classifier"];cache=st["cache"];base_trained=set(st.get("base_trained",st.get("trained",[])));deployment_threshold=st.get("deployment_threshold")
  fitted=bool(st.get("fitted",hasattr(clf,"classes_")));resumed=True
  starting_checkpoint_phase=st.get("phase")
  resume_kind=("interrupted_run_resume" if st.get("phase") in ("embedding","training","paused") else "warm_start_from_completed_checkpoint")
  if starting_checkpoint_phase=="complete" and fitted:
   source_checkpoint_completed_epochs=completed_checkpoint_epochs(st)
   checkpoint_epoch_metadata_incomplete=source_checkpoint_completed_epochs is None
   if checkpoint_epoch_metadata_incomplete:
    resume_kind="warm_start_from_completed_checkpoint_with_incomplete_epoch_metadata"
  if a.evaluate_only:
   if not a.legacy_dataset:validate_evaluation_checkpoint(st,data_sha,fps)
   same_run=True
  if st.get("data_sha256")==data_sha and st.get("training_plan_sha256")==plan and st.get("phase") in ("embedding","training","paused","complete"):
   same_run=True;new=set(st.get("pending_new",[]));completed_epochs=int(st.get("completed_epochs",0))
   if st.get("rng_state"):rng.bit_generator.state=st["rng_state"]
  else:
   base_trained=set(st.get("trained",[]))
 new=new if same_run else ({str(q["query_id"]) for q in groups["train"]}-base_trained)
 if a.evaluate_only:new=set()
 fresh=[] if a.evaluate_only else [x for x in pairs["train"] if str(x[0]["query_id"]) in new]
 replay=[]
 if not a.evaluate_only and base_trained and a.replay_fraction:
  prev=[x for x in pairs["train"] if str(x[0]["query_id"]) in base_trained]
  prev.sort(key=lambda x:hashlib.sha256((str(x[0]["query_id"])+str(x[1]["doc_id"])).encode()).hexdigest())
  replay_fraction=1.0 if resume_kind=="warm_start_from_completed_checkpoint_with_incomplete_epoch_metadata" else a.replay_fraction
  replay=prev[:max(1,int(len(prev)*replay_fraction))] if prev else []
 train=fresh+replay
 if a.evaluate_only:train=[]
 if same_run and completed_epochs>=a.epochs:train=[]
 if not a.evaluate_only and not train:
  raise ValueError("resume would perform no training: no eligible fresh/replay pairs or target epochs already reached; increase epochs or provide new training queries")
 def state(phase,status):
  trained=base_trained if phase!="complete" else base_trained|new
  return {"version":VERSION,"model":MODEL,"seed":a.seed,"classifier":clf,"cache":cache,"trained":sorted(trained),
   "base_trained":sorted(base_trained),"pending_new":sorted(new),"fingerprints":fps,"data_sha256":data_sha,
   "training_plan_sha256":plan,"phase":phase,"status":status,"completed_epochs":completed_epochs,
   "target_epochs":a.epochs,"rng_state":rng.bit_generator.state,"fitted":fitted,"deployment_threshold":deployment_threshold}
 def checkpoint(phase,status):
  atomic_checkpoint(a.checkpoint_out,state(phase,status))
 maybe_checkpoint(a.evaluate_only,checkpoint,"embedding","running")
 if a.evaluate_only and train:
  raise AssertionError("evaluation-only mode must never prepare classifier training pairs")
 allp=embedding_pairs(pairs,train,a.evaluate_only)
 print("Execution mode: EVALUATION ONLY (checkpoint inference; classifier fitting disabled)" if a.evaluate_only else "Execution mode: TRAINING/RESUME (classifier fitting enabled)",flush=True)
 print(f"Embedding pairs selected: {len(allp)}; classifier training pairs selected: {len(train)}",flush=True)
 def on_batch(index,total):
  if index%a.checkpoint_every_batches==0 or index==total:maybe_checkpoint(a.evaluate_only,checkpoint,"embedding","running")
  if budget_expired():
   maybe_checkpoint(a.evaluate_only,checkpoint,"paused","paused")
   raise PauseTraining()
 try:
  embed([t for q,c in allp for t in ("query: "+q["query"],"passage: "+c["text"])],a.embedding_url,cache,on_batch)
  if budget_expired():
   maybe_checkpoint(a.evaluate_only,checkpoint,"paused","paused");raise PauseTraining()
  X=y=None
  if train:
   X,y,_=features(train,cache);cnt=Counter(y.tolist())
   if len(cnt)<2:raise ValueError("training batch requires positive and negative labels")
   w=np.asarray([len(y)/(2*cnt[int(v)]) for v in y])
   for ep in range(completed_epochs,a.epochs):
    if budget_expired():
     maybe_checkpoint(a.evaluate_only,checkpoint,"paused","paused");raise PauseTraining()
    clf.partial_fit(X,y,classes=np.array([0,1]) if not fitted else None,sample_weight=w)
    fitted=True;completed_epochs=ep+1;epochs_this_run+=1;training_updates+=1
    maybe_checkpoint(a.evaluate_only,checkpoint,"training","running")
    if budget_expired():
     maybe_checkpoint(a.evaluate_only,checkpoint,"paused","paused");raise PauseTraining()
 except PauseTraining:
  maybe_checkpoint(a.evaluate_only,checkpoint,"paused","paused")
  report={"metadata":{"status":"paused","complete":False,"pause_reason":STOP_REASON or "requested","completed_epochs":completed_epochs,"target_epochs":a.epochs,"training_epochs_this_run":epochs_this_run,"training_updates_this_run":training_updates,"training_performed":training_updates>0,"resumed":resumed,"resume_kind":resume_kind,"starting_checkpoint_phase":starting_checkpoint_phase,"dataset_sha256":data_sha,"checkpoint_path":str(a.checkpoint_out),"message":("Evaluation was interrupted; rerun it with the original checkpoint." if a.evaluate_only else "Resume this run using its checkpoint artifact; completed epochs and embedding cache are preserved.")}}
  write_report(a.report_dir,report);print(json.dumps(report,ensure_ascii=False,indent=2));return 0
 if not fitted:raise ValueError("classifier has no completed training epoch")
 ev={}
 for s in groups:
  ex,ey,meta=features(pairs[s],cache);ev[s]=(ey,meta,clf.predict_proba(ex)[:,1],ex[:,-1])
 cut=choose(ev["validation"][0],ev["validation"][2],a.target_precision)
 deployment_threshold=cut
 base_cut=choose(ev["validation"][0],ev["validation"][3],a.target_precision)
 report={"metadata":{"status":"complete","complete":True,"model":MODEL,"embedding_dimension":DIM,
  "classifier_parameters":int(clf.coef_.size+clf.intercept_.size),"feature_dimension":1537,
  "queries":{s:len(groups[s]) for s in groups},"judged_pairs":{s:len(pairs[s]) for s in groups},
  "label_sources":dict(Counter(c.get("label_source","unknown") for q in qs for c in q["candidates"] if c.get("label") in (0,1))),
  "new_training_queries":len(new),"new_training_pairs":len(fresh),"replay_pairs":len(replay),
  "completed_epochs":completed_epochs,"target_epochs":a.epochs,"training_epochs_this_run":epochs_this_run,"training_updates_this_run":training_updates,"threshold":cut,"e5_cosine_threshold":base_cut,
  "target_precision":a.target_precision,"resumed":resumed,"resume_kind":resume_kind,"starting_checkpoint_phase":starting_checkpoint_phase,"source_checkpoint_completed_epochs":source_checkpoint_completed_epochs,"checkpoint_epoch_metadata_incomplete":checkpoint_epoch_metadata_incomplete,"continued_interrupted_run":same_run,
  "dataset_sha256":data_sha,"evaluation_mode":"legacy_checkpoint_split_only" if a.legacy_dataset else ("checkpoint_only" if a.evaluate_only else "train_or_resume"),
  "legacy_source_dataset_sha256":legacy_data_sha,
  "source_checkpoint_sha256":hashlib.sha256(Path(a.checkpoint_in).read_bytes()).hexdigest() if a.checkpoint_in else None,
  "training_performed":training_updates>0,
  "warning":"MIRACL judgments and PQuAD annotations are dataset-provided labels; unjudged passages are excluded. Legacy evaluation permits split-field changes only after exact provenance and content checks."}}
 for s in ev:
  ey,meta,sc,cos=ev[s]
  report[s]={"aggregate_diagnostic":{"method_b":{"pair":pair_metrics(ey,sc,cut),"ranking":ranking(*ranking_subset(groups[s],meta,sc),cut)},
   "e5_cosine_baseline":{"pair":pair_metrics(ey,cos,base_cut),"ranking":ranking(*ranking_subset(groups[s],meta,cos),base_cut)}},"by_dataset":{}}
  for dataset_name in sorted({str(q.get("source",{}).get("dataset","unknown")) for q in groups[s]}):
   subset=[(q,c) for q,c in pairs[s] if str(q.get("source",{}).get("dataset","unknown"))==dataset_name]
   if not subset:continue
   dx,dy,dmeta=features(subset,cache);ds=clf.predict_proba(dx)[:,1];dc=dx[:,-1]
   subset_rows=[q for q in groups[s] if str(q.get("source",{}).get("dataset","unknown"))==dataset_name]
   item={"method_b":{"pair":pair_metrics(dy,ds,cut)},"e5_cosine_baseline":{"pair":pair_metrics(dy,dc,base_cut)}}
   if dataset_name=="MIRACL":
    item["method_b"]["ranking"]=ranking(subset_rows,dmeta,ds,cut)
    item["e5_cosine_baseline"]["ranking"]=ranking(subset_rows,dmeta,dc,base_cut)
   else:
    item["ranking_note"]="PQuAD is passage-level answerability with one annotated context per query; ranking metrics are intentionally omitted."
    pquad_unanswerable={str(q["query_id"]) for q in subset_rows if q.get("candidates") and all(x.get("label")==0 for x in q["candidates"])}
    byq=defaultdict(list)
    for (qid,_),score in zip(dmeta,ds):byq[qid].append(float(score))
    accepted=[any(v>=cut for v in byq.get(qid,[])) for qid in pquad_unanswerable]
    item["method_b"]["unanswerable_false_accept_rate"]=float(np.mean(accepted)) if accepted else None
    byq_base=defaultdict(list)
    for (qid,_),score in zip(dmeta,dc):byq_base[qid].append(float(score))
    accepted_base=[any(v>=base_cut for v in byq_base.get(qid,[])) for qid in pquad_unanswerable]
    item["e5_cosine_baseline"]["unanswerable_false_accept_rate"]=float(np.mean(accepted_base)) if accepted_base else None
   report[s]["by_dataset"][dataset_name]=item
 maybe_checkpoint(a.evaluate_only,checkpoint,"complete","complete")
 write_report(a.report_dir,report)
 print(json.dumps(report,ensure_ascii=False,indent=2))
 return 0

if __name__=="__main__":
 try:sys.exit(main())
 except Exception as e:
  print("ERROR:",e,file=sys.stderr);raise
