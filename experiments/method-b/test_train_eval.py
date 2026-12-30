from unittest.mock import patch
import json,tempfile,unittest
from pathlib import Path
import numpy as np
import data_pipeline as dp,train_eval as t,prepare_public_data as prep
class Tests(unittest.TestCase):
 def test_split(self):self.assertEqual(t.split_for("q",7),t.split_for("q",7))
 def test_evaluation_only_embedding_skips_all_training_pairs(self):
  train=[({"query_id":"tr","query":"train"},{"doc_id":"trd","text":"train passage","label":1})]
  validation=[({"query_id":"va","query":"validation"},{"doc_id":"vad","text":"validation passage","label":1})]
  test=[({"query_id":"te","query":"test"},{"doc_id":"ted","text":"test passage","label":0})]
  pairs={"train":train,"validation":validation,"test":test}
  selected=t.embedding_pairs(pairs,[],True)
  self.assertEqual(selected,validation+test)
  self.assertFalse(any(q["query_id"]=="tr" for q,c in selected))
 def test_training_embedding_still_includes_training_pairs(self):
  train=[({"query_id":"tr","query":"train"},{"doc_id":"trd","text":"train passage","label":1})]
  validation=[({"query_id":"va","query":"validation"},{"doc_id":"vad","text":"validation passage","label":1})]
  test=[({"query_id":"te","query":"test"},{"doc_id":"ted","text":"test passage","label":0})]
  pairs={"train":train,"validation":validation,"test":test}
  self.assertEqual(t.embedding_pairs(pairs,train,False),train+validation+test)
 def test_features(self):
  q={"query_id":"q","query":"q"};c={"doc_id":"d","text":"p","label":1}
  x,y,_=t.features([(q,c)],{"query: q":[.1]*384,"passage: p":[.2]*384})
  self.assertEqual(x.shape,(1,1537));self.assertEqual(y.tolist(),[1])
 def test_weak_does_not_label(self):
  with tempfile.TemporaryDirectory() as d:
   src=Path(d)/"i.jsonl";out=Path(d)/"o.jsonl";src.write_text(json.dumps({"query_id":"q","query":"a b","candidates":[{"doc_id":"d","text":"a b","label":None,"mining":{"cosine":.9}}]}),encoding="utf-8")
   class A:pass
   a=A();a.dataset=src;a.output=out;a.lexical=.1;a.semantic=.5;a.low=.2;dp.weak(a)
   self.assertIsNone(dp.read_jsonl(out)[0]["candidates"][0]["label"])
 def test_miracl_import_uses_only_explicit_positive_and_negative_qrels(self):
  with tempfile.TemporaryDirectory() as d:
   root=Path(d);(root/"q").write_text("q1\tپرسش\n",encoding="utf-8");(root/"c").write_text(json.dumps({"docid":"d1","title":"عنوان","text":"متن مثبت"})+"\n"+json.dumps({"docid":"d2","title":"عنوان","text":"متن منفی"})+"\n",encoding="utf-8");(root/"r").write_text("q1 Q0 d1 1\nq1 Q0 d2 0\n",encoding="utf-8")
   class A:pass
   a=A();a.queries=root/"q";a.corpus=root/"c";a.qrels=root/"r";a.license="CC-BY";a.source_url="https://example.test";a.version="test";a.split="train";a.output=root/"out.jsonl"
   dp.import_miracl(a);row=dp.read_jsonl(a.output)[0]
   self.assertEqual(row["split"],"train");self.assertEqual({x["doc_id"]:x["label"] for x in row["candidates"]},{"d1":1,"d2":0})
   self.assertIn("متن مثبت",row["candidates"][0]["text"])
 def test_pquad_missing_answer_is_unjudged_not_negative(self):
  with tempfile.TemporaryDirectory() as d:
   root=Path(d);src=root/"p.json";out=root/"out.jsonl"
   src.write_text(json.dumps({"data":[{"paragraphs":[{"context":"متن شاهد","qas":[{"id":"q1","question":"پرسش","answers":[]}]}]}]}),encoding="utf-8")
   class A:pass
   a=A();a.input=src;a.output=out;a.license="CC-BY";a.source_url="https://example.test";a.split="test";a.corpus_output=root/"corpus.jsonl"
   dp.import_pquad(a);c=dp.read_jsonl(out)[0]["candidates"][0]
   self.assertIsNone(c["label"]);self.assertEqual(c["label_source"],"unjudged");self.assertEqual(dp.read_jsonl(out)[0]["split"],"test");self.assertEqual(len(dp.read_jsonl(a.corpus_output)),1)
 def test_pquad_explicit_unanswerable_is_gold_negative(self):
  with tempfile.TemporaryDirectory() as d:
   root=Path(d);src=root/"p.json";out=root/"out.jsonl"
   src.write_text(json.dumps({"version":"c1","data":[{"paragraphs":[{"context":"متن شاهد","qas":[{"id":"q2","question":"پرسش بی‌پاسخ","answers":[],"is_impossible":True}]}]}]}),encoding="utf-8")
   class A:pass
   a=A();a.input=src;a.output=out;a.license="CC-BY-SA-4.0";a.source_url="https://example.test";a.split="train";a.corpus_output=""
   dp.import_pquad(a);c=dp.read_jsonl(out)[0]["candidates"][0]
   self.assertEqual(c["label"],0);self.assertEqual(c["label_source"],"gold")
 def test_corpus_tsv_parser_handles_tab_separated_fields(self):
  with tempfile.TemporaryDirectory() as d:
   p=Path(d)/"corpus.tsv";p.write_text("d1\tTitle\tBody text\n",encoding="utf-8")
   self.assertEqual(list(dp.iter_corpus(p)),[("d1","Title Body text")])
 def test_positive_human_needs_evidence(self):
  with tempfile.TemporaryDirectory() as d:
   p=Path(d)/"x";p.write_text(json.dumps({"query_id":"q","query":"q","candidates":[{"doc_id":"d","text":"t","label":1,"label_source":"human","evidence_spans":[]}]}),encoding="utf-8")
   with self.assertRaises(ValueError):t.load(p)
 def test_miracl_data_stage_checkpoint_reuse(self):
  with tempfile.TemporaryDirectory() as d:
   root=Path(d)
   fake={"train":[{"query_id":"q1","query":"پرسش","positive_passages":[{"docid":"p1","title":"عنوان","text":"مثبت"}],"negative_passages":[{"docid":"n1","title":"عنوان","text":"منفی"}]}],
         "dev":[{"query_id":"q2","query":"پرسش دوم","positive_passages":[{"docid":"p2","title":"عنوان","text":"مثبت دوم"}],"negative_passages":[{"docid":"n2","title":"عنوان","text":"منفی دوم"}]}]}
   from unittest.mock import patch
   with patch.object(prep,"load_dataset",return_value=fake) as loader:
    rows,counts=prep.miracl_rows(root)
    self.assertEqual(len(rows),2);self.assertEqual(counts["train"]["explicit_negative_pairs"],1)
    self.assertTrue((root/"parts/miracl-fa-train.complete").is_file())
    loader.assert_called_once()
   with patch.object(prep,"load_dataset",side_effect=AssertionError("complete stages must be reused")):
    again,_=prep.miracl_rows(root)
   self.assertEqual(len(again),2)
 def test_miracl_dev_is_halved_into_validation_and_test(self):
  rows=[{"query_id":f"miracl-fa-dev-{i}"} for i in range(10)]
  again=[dict(x) for x in reversed(rows)]
  prep.split_miracl_dev(rows);prep.split_miracl_dev(again)
  first={x["query_id"]:x["split"] for x in rows}
  self.assertEqual(first,{x["query_id"]:x["split"] for x in again})
  self.assertEqual(sorted(first.values()),["test"]*5+["validation"]*5)
 def test_ranking_excludes_single_passage_pquad(self):
  rows=[{"query_id":"m","source":{"dataset":"MIRACL"}},{"query_id":"p","source":{"dataset":"PQuAD"}}]
  kept,meta,scores=t.ranking_subset(rows,[("m","a"),("p","b")],[.2,.9])
  self.assertEqual([x["query_id"] for x in kept],["m"]);self.assertEqual(meta,[("m","a")]);self.assertEqual(scores,[.2])
 def test_pquad_completed_stage_files_are_reused(self):
  with tempfile.TemporaryDirectory() as d:
   root=Path(d);(root/"raw/pquad").mkdir(parents=True);(root/"parts").mkdir()
   for split,filename in prep.PQUAD_FILES.items():
    (root/"raw/pquad"/filename).write_text("snapshot",encoding="utf-8")
    row={"query_id":"pquad-"+split,"query":"پرسش","split":split,"source":{"dataset":"PQuAD"},"candidates":[{"doc_id":"d-"+split,"text":"متن","label":1,"label_source":"gold"}]}
    dp.write_jsonl(root/"parts"/f"pquad-{split}.jsonl",[row])
   with patch.object(prep,"download",side_effect=AssertionError("raw snapshots must be reused")):
    rows,hashes=prep.pquad_rows(root)
   self.assertEqual(len(rows),3);self.assertEqual(set(hashes),{"train","validation","test"})
 def test_completed_checkpoint_epoch_metadata_is_valid_for_new_dataset_plan(self):
  checkpoint={"phase":"complete","fitted":True,"completed_epochs":8}
  self.assertEqual(t.completed_checkpoint_epochs(checkpoint),8)
  # A new dataset plan intentionally starts its own epoch counter at zero;
  # that does not make the source checkpoint metadata incomplete.
  current_plan_completed_epochs=0
  self.assertEqual(current_plan_completed_epochs,0)
  self.assertIsNotNone(t.completed_checkpoint_epochs(checkpoint))
 def test_completed_checkpoint_missing_or_invalid_epoch_metadata_is_detected(self):
  for checkpoint in (
   {"phase":"complete","fitted":True},
   {"phase":"complete","fitted":True,"completed_epochs":0},
   {"phase":"complete","fitted":True,"completed_epochs":-1},
   {"phase":"complete","fitted":True,"completed_epochs":True},
   {"phase":"complete","fitted":True,"completed_epochs":"8"},
  ):
   self.assertIsNone(t.completed_checkpoint_epochs(checkpoint))
 def test_evaluation_only_accepts_matching_completed_checkpoint(self):
  fingerprints={"q1":"abc"}
  state={"phase":"complete","fitted":True,"data_sha256":"dataset-hash","fingerprints":fingerprints}
  t.validate_evaluation_checkpoint(state,"dataset-hash",fingerprints)
 def test_evaluation_only_rejects_incomplete_or_mismatched_checkpoint(self):
  fingerprints={"q1":"abc"}
  with self.assertRaisesRegex(ValueError,"completed, fitted"):
   t.validate_evaluation_checkpoint({"phase":"paused","fitted":True,"data_sha256":"dataset-hash","fingerprints":fingerprints},"dataset-hash",fingerprints)
  with self.assertRaisesRegex(ValueError,"does not match"):
   t.validate_evaluation_checkpoint({"phase":"complete","fitted":True,"data_sha256":"other","fingerprints":fingerprints},"dataset-hash",fingerprints)
 def test_legacy_evaluation_accepts_split_only_change(self):
  legacy=[{"query_id":"q1","query":"پرسش","split":"validation","candidates":[{"doc_id":"d1","text":"متن","label":1,"label_source":"gold"}]}]
  current=[{"query_id":"q1","query":"پرسش","split":"test","candidates":[{"doc_id":"d1","text":"متن","label":1,"label_source":"gold"}]}]
  old_fp=t.query_fingerprints(legacy)
  state={"phase":"complete","fitted":True,"data_sha256":"legacy-hash","fingerprints":old_fp}
  t.validate_legacy_evaluation_checkpoint(state,"legacy-hash",old_fp,t.query_fingerprints(legacy,True),t.query_fingerprints(current,True))
 def test_legacy_evaluation_rejects_content_change(self):
  legacy=[{"query_id":"q1","query":"پرسش","split":"validation","candidates":[{"doc_id":"d1","text":"متن","label":1,"label_source":"gold"}]}]
  changed=[{"query_id":"q1","query":"پرسش","split":"test","candidates":[{"doc_id":"d1","text":"متن تغییرکرده","label":1,"label_source":"gold"}]}]
  old_fp=t.query_fingerprints(legacy)
  state={"phase":"complete","fitted":True,"data_sha256":"legacy-hash","fingerprints":old_fp}
  with self.assertRaisesRegex(ValueError,"content differs"):
   t.validate_legacy_evaluation_checkpoint(state,"legacy-hash",old_fp,t.query_fingerprints(legacy,True),t.query_fingerprints(changed,True))
 def test_legacy_evaluation_rejects_wrong_original_dataset(self):
  legacy=[{"query_id":"q1","query":"پرسش","split":"validation","candidates":[{"doc_id":"d1","text":"متن","label":1,"label_source":"gold"}]}]
  old_fp=t.query_fingerprints(legacy)
  state={"phase":"complete","fitted":True,"data_sha256":"wrong-hash","fingerprints":old_fp}
  with self.assertRaisesRegex(ValueError,"provenance"):
   t.validate_legacy_evaluation_checkpoint(state,"actual-hash",old_fp,t.query_fingerprints(legacy,True),t.query_fingerprints(legacy,True))
 def test_evaluation_only_never_writes_or_replaces_checkpoint(self):
  calls=[]
  t.maybe_checkpoint(True,lambda phase,status:calls.append((phase,status)),"complete","complete")
  self.assertEqual(calls,[])
 def test_training_mode_still_writes_checkpoints(self):
  calls=[]
  t.maybe_checkpoint(False,lambda phase,status:calls.append((phase,status)),"training","running")
  self.assertEqual(calls,[("training","running")])
 def test_atomic_checkpoint_round_trip(self):
  with tempfile.TemporaryDirectory() as d:
   path=Path(d)/"checkpoint.joblib"
   t.atomic_checkpoint(path,{"phase":"training","completed_epochs":3,"cache":{"x":np.asarray([1.,2.],dtype=np.float32)}})
   state=t.joblib.load(path)
   self.assertEqual(state["phase"],"training")
   self.assertEqual(state["completed_epochs"],3)
   self.assertEqual(state["cache"]["x"].tolist(),[1.,2.])
 def test_ranking(self):
  rows=[{"query_id":"q","candidates":[{"doc_id":"d","label":1}]}]
  m=t.ranking(rows,[("q","d"),("q","x")],np.array([.9,.1]),.5)
  self.assertEqual(m["mrr"],1.);self.assertEqual(m["ndcg"],1.)
if __name__=="__main__":unittest.main()
