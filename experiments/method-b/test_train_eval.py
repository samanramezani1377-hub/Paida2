import unittest, numpy as np, train_eval as t
class T(unittest.TestCase):
 def test_split_stable(self): self.assertEqual(t.part("x",2),t.part("x",2))
 def test_feature_width(self):
  x,y=t.xy([("a","b","q","p",1)],{"query: q":[.1]*384,"passage: p":[.2]*384});self.assertEqual(x.shape,(1,1537));self.assertEqual(y.tolist(),[1])
 def test_labels(self):
  cs=[{"id":"a","query":"qa","answerable":True,"pages":[{"body":"a"}]},{"id":"b","query":"qb","answerable":False,"pages":[{"body":"b"}]}];old=t.part;t.part=lambda cid,seed:"train"
  try:
   z={(r[0],r[1]):r[4] for r in t.make_pairs(cs,"train",1)};self.assertEqual(z[("a","a")],1);self.assertEqual(z[("a","b")],0);self.assertEqual(z[("b","b")],0)
  finally:t.part=old
if __name__=="__main__":unittest.main()
