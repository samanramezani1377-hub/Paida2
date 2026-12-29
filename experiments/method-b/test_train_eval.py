import json,tempfile,unittest
from pathlib import Path
import numpy as np
import data_pipeline as dp,train_eval as t
class Tests(unittest.TestCase):
 def test_split(self):self.assertEqual(t.split_for("q",7),t.split_for("q",7))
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
 def test_positive_human_needs_evidence(self):
  with tempfile.TemporaryDirectory() as d:
   p=Path(d)/"x";p.write_text(json.dumps({"query_id":"q","query":"q","candidates":[{"doc_id":"d","text":"t","label":1,"label_source":"human","evidence_spans":[]}]}),encoding="utf-8")
   with self.assertRaises(ValueError):t.load(p)
 def test_ranking(self):
  rows=[{"query_id":"q","candidates":[{"doc_id":"d","label":1}]}]
  m=t.ranking(rows,[("q","d"),("q","x")],np.array([.9,.1]),.5)
  self.assertEqual(m["mrr"],1.);self.assertEqual(m["ndcg"],1.)
if __name__=="__main__":unittest.main()
