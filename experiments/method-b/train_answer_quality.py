import argparse,hashlib,json,os,re
from pathlib import Path
import joblib,numpy as np,requests
from sklearn.linear_model import SGDClassifier
from sklearn.metrics import precision_score,recall_score,confusion_matrix
MODEL="intfloat/multilingual-e5-small";DIM=384;VERSION=3
def norm(s):
 t=str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹يك","01234567890123456789یک")
 return " ".join(re.findall(r"[\w]+",str(s).translate(t).lower().replace("\u200c"," "),flags=re.UNICODE))
def split_sentences(s): return [x.strip() for x in re.split(r"(?<=[.!?؟؛])\s+|[\r\n]+",s) if x.strip()]
def answer_match(s,answers,facts):
 h=" "+norm(s)+" "
 return any((" "+norm(a)+" ") in h for a in answers if norm(a)) or any(norm(f) in h for f in facts if norm(f))
def load_examples(path):
 out=[]
 for no,line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(),1):
  if not line.strip():continue
  q=json.loads(line)
  if not q.get("id") or not q.get("query") or not isinstance(q.get("pages"),list):raise ValueError(f"invalid case line {no}")
  if q.get("answerable") and not (q.get("accepted_answers") or q.get("expected_facts")):raise ValueError("answerable case lacks references: "+q["id"])
  qterms=set(norm(q["query"]).split())-{"چی","چیست","چیه","چه","کجا","کجاست","کی","چند","چگونه","چطور","کیست","کدام","چقدر","چرا","آیا","نام","اسم","را","از","به","در","و","یا","با","برای","این","آن","یک","است","هست"}
  seen=set()
  for p in q["pages"]:
   if not p.get("url","").startswith(("http://","https://")):continue
   for s in split_sentences((p.get("description","")+"\n"+p.get("body","")).strip()):
    k=norm(s)
    terms=set(k.split())
    if not 18<=len(s)<=360 or len(terms)<4 or k in seen or not (qterms & terms):continue
    if s.startswith(("در این مقاله","در ادامه","برای اطلاعات بیشتر","روی لینک","کلیک کنید","این صفحه")):continue
    seen.add(k);positive=bool(q.get("answerable")) and answer_match(s,q.get("accepted_answers",[]),q.get("expected_facts",[]))
    out.append({"case_id":q["id"],"query":q["query"],"text":s,"label":int(positive),"answerable":bool(q.get("answerable"))})
 if not out or {e["label"] for e in out}!={0,1}:raise ValueError("both answer-bearing positive and negative sentences are required")
 return out
def split_id(i):
 n=int(hashlib.sha256(i.encode()).hexdigest()[:8],16)%100
 return "test" if n<20 else ("validation" if n<35 else "train")
def embed(texts,url):
 out=[]
 for i in range(0,len(texts),32):
  b=texts[i:i+32];r=requests.post(url.rstrip("/")+"/embed",json={"inputs":b,"truncate":True},timeout=180);r.raise_for_status()
  if len(r.json())!=len(b):raise ValueError("embedding batch mismatch")
  for v in r.json():
   a=np.asarray(v,dtype=np.float32)
   if a.shape!=(DIM,) or not np.isfinite(a).all():raise ValueError("invalid E5 vector")
   out.append(a)
 return out
def features(rows,v):
 x=np.empty((len(rows),1537),dtype=np.float32);y=np.array([r["label"] for r in rows],dtype=np.int64)
 for i in range(len(rows)):
  q,p=v[2*i],v[2*i+1];qn,pn=np.linalg.norm(q),np.linalg.norm(p)
  x[i,:384]=q;x[i,384:768]=p;x[i,768:1152]=np.abs(q-p);x[i,1152:1536]=q*p;x[i,-1]=float(q@p/(qn*pn)) if qn and pn else 0
 return x,y
def threshold(y,s,target):
 opts=[]
 for t in sorted(set([0.,1.000001]+s.tolist())):
  pred=s>=t;pr=precision_score(y,pred,zero_division=0);re=recall_score(y,pred,zero_division=0)
  if pred.sum() and pr>=target:opts.append((re,pr,float(t)))
 return max(opts)[2] if opts else 1.000001
def evaluate(rows,y,s,t):
 pred=(s>=t).astype(int);tn,fp,fn,tp=confusion_matrix(y,pred,labels=[0,1]).ravel();cases={}
 for e,p in zip(rows,pred):
  c=cases.setdefault(e["case_id"],{"answerable":e["answerable"],"pred_answer":False,"pred_any":False});c["pred_any"]|=bool(p);c["pred_answer"]|=bool(e["label"] and p)
 aa=[c for c in cases.values() if c["answerable"]];ua=[c for c in cases.values() if not c["answerable"]]
 missed=sum(not c["pred_answer"] for c in aa);false=sum(c["pred_any"] for c in ua)
 return {"candidate_examples":len(rows),"candidate_precision":float(precision_score(y,pred,zero_division=0)),"candidate_recall":float(recall_score(y,pred,zero_division=0)),"tn":int(tn),"fp":int(fp),"fn":int(fn),"tp":int(tp),"answerable_cases":len(aa),"unanswerable_cases":len(ua),"false_abstention_cases":missed,"false_answer_cases":false,"false_abstention_rate":missed/len(aa) if aa else 0.,"false_answer_rate":false/len(ua) if ua else 0.}
def dump(s,p):
 p=Path(p);p.parent.mkdir(parents=True,exist_ok=True);tmp=p.with_suffix(p.suffix+".tmp");joblib.dump(s,tmp,compress=3)
 with tmp.open("rb+") as f:os.fsync(f.fileno())
 os.replace(tmp,p)
def main():
 a=argparse.ArgumentParser()
 for name,kw in [("--dataset",{"required":True}),("--embedding-url",{"required":True}),("--checkpoint-in",{"default":""}),("--checkpoint-out",{"required":True}),("--report-dir",{"required":True}),("--epochs",{"type":int,"default":8}),("--seed",{"type":int,"default":20261229}),("--target-precision",{"type":float,"default":.9}),("--positive-weight",{"type":float,"default":2.}),("--source-run-id",{"default":""})]:a.add_argument(name,**kw)
 z=a.parse_args()
 if z.epochs<1 or not .5<=z.target_precision<1 or z.positive_weight<1:raise ValueError("invalid training configuration")
 rows=load_examples(z.dataset);groups={s:[e for e in rows if split_id(e["case_id"])==s] for s in ("train","validation","test")}
 for s,g in groups.items():
  if not g or {e["label"] for e in g}!={0,1}:raise ValueError(f"{s} split must contain both labels")
 if len({e["case_id"] for e in groups["train"] if e["label"]})<2:raise ValueError("need two positive training cases")
 selected=sum((groups[s] for s in ("train","validation","test")),[])
 vec=embed([t for e in selected for t in ("query: "+e["query"],"passage: "+e["text"])],z.embedding_url);x,y=features(selected,vec)
 ix={s:np.array([i for i,e in enumerate(selected) if split_id(e["case_id"])==s]) for s in groups}
 old=joblib.load(z.checkpoint_in) if z.checkpoint_in else None
 if old:
  if old.get("version")!=VERSION or old.get("model")!=MODEL or old.get("seed")!=z.seed:raise ValueError("checkpoint version/model/seed mismatch")
  clf=old["classifier"]
  if not hasattr(clf,"classes_") or clf.coef_.shape[1]!=1537:raise ValueError("source is not a fitted 1537-feature Method B checkpoint")
  if not hasattr(clf,"partial_fit"):raise ValueError("source classifier cannot be resumed")
 else:clf=SGDClassifier(loss="log_loss",alpha=.0001,random_state=z.seed,average=True)
 tr=ix["train"];ty=y[tr];counts=np.bincount(ty,minlength=2)
 weights=np.array([len(ty)/(2*counts[int(v)])*(z.positive_weight if v else 1.) for v in ty])
 prev=int((old or {}).get("completed_epochs",0) or 0)
 for ep in range(z.epochs):
  clf.partial_fit(x[tr],ty,classes=np.array([0,1]) if not hasattr(clf,"classes_") else None,sample_weight=weights)
  dump({"version":VERSION,"model":MODEL,"seed":z.seed,"classifier":clf,"cache":{},"trained":[],"base_trained":[],"pending_new":[],"fingerprints":{},"data_sha256":hashlib.sha256(Path(z.dataset).read_bytes()).hexdigest(),"training_plan_sha256":"answer-quality-v1","phase":"training","status":"running","completed_epochs":prev+ep+1,"target_epochs":prev+z.epochs,"rng_state":None,"fitted":True,"deployment_threshold":None,"training_objective":"answer-bearing evidence correctness","source_run_id":z.source_run_id},z.checkpoint_out)
 cut=threshold(y[ix["validation"]],clf.predict_proba(x[ix["validation"]])[:,1],z.target_precision)
 rep={s:evaluate([selected[i] for i in ix[s]],y[ix[s]],clf.predict_proba(x[ix[s]])[:,1],cut) for s in ("validation","test")}
 st=joblib.load(z.checkpoint_out);st.update(phase="complete",status="complete",deployment_threshold=cut,completed_epochs=prev+z.epochs,target_epochs=prev+z.epochs);dump(st,z.checkpoint_out)
 m={"status":"complete","model":MODEL,"embedding_dimension":384,"feature_dimension":1537,"classifier_parameters":int(clf.coef_.size+clf.intercept_.size),"source_checkpoint_run_id":z.source_run_id if z.source_run_id not in ("","0") else None,"training_examples":len(tr),"positive_examples":int((ty==1).sum()),"negative_examples":int((ty==0).sum()),"additional_epochs":z.epochs,"completed_epochs_total":prev+z.epochs,"threshold":cut,"validation_precision":rep["validation"]["candidate_precision"],"validation_recall":rep["validation"]["candidate_recall"],"test_precision":rep["test"]["candidate_precision"],"test_recall":rep["test"]["candidate_recall"],"false_abstention_rate":rep["test"]["false_abstention_rate"],"false_answer_rate":rep["test"]["false_answer_rate"],"positive_weight":z.positive_weight,"dataset_sha256":st["data_sha256"]}
 report={"metadata":m,"splits":rep};d=Path(z.report_dir);d.mkdir(parents=True,exist_ok=True);(d/"answer-quality-report.json").write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding="utf-8");(d/"answer-quality-summary.md").write_text("# Answer quality training\n\n"+json.dumps(report,ensure_ascii=False,indent=2),encoding="utf-8");print(json.dumps(report,ensure_ascii=False,indent=2))
if __name__=="__main__":main()
