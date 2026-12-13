"""Reference integer accounting only. No cryptographic or blockchain enforcement."""
from dataclasses import dataclass, field
from itertools import product
U=1_000_000
@dataclass
class Meter:
    cap:int=50*U; rate:int=12_000; limit:int=1000
    ids:set=field(default_factory=set); handover:bool=False; resumed:bool=False; closed:bool=False
    def accept(self, job):
        if self.closed or not self.handover or not isinstance(job,int) or not 0<=job<self.limit or job in self.ids: return False
        if (len(self.ids)+1)*self.rate+18*U>self.cap:return False
        self.ids.add(job); return True
    def settle(self):
        if self.closed or not self.handover or not self.resumed: raise ValueError('not settleable')
        self.closed=True; p=len(self.ids)*self.rate; s=15*U; f=3*U; r=self.cap-p-s-f
        assert r>=0 and p+s+f+r==self.cap
        return p,s,f,r
if __name__=='__main__':
    for n in range(1001):
        m=Meter(); assert not m.accept(0); m.handover=True
        for i in range(n):assert m.accept(i) and not m.accept(i)
        assert not m.accept(1000); m.resumed=True; p,s,f,r=m.settle();assert p==n*12000 and p+s+f+r==50*U
        assert not m.accept(0)
        try:m.settle();raise AssertionError('replay')
        except ValueError:pass
    print('PASS: 1001 delivery counts; duplicate, over-limit and post-close rejection; conservation. Example: 12 + 15 + 3 + 20 = 50.')
