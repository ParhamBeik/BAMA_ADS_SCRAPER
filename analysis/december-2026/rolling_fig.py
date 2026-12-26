import json,sys,matplotlib;matplotlib.use('pdf');import matplotlib.pyplot as plt;from datetime import date
plt.rcParams.update({'font.size':9,'font.family':'serif'});R=json.load(open(sys.argv[1]));x=[date.fromisoformat(r['cut']) for r in R]
f,a=plt.subplots(1,2,figsize=(7,2.1))
for k,l,c,m in(('M','Corrected model','#1f4e9c','o'),('P','Peers','#8a8a8a','s')):
    a[0].plot(x,[r['m'+k] for r in R],c=c,marker=m,ms=3,lw=1,label=l);a[1].plot(x,[r['c'+k] for r in R],c=c,marker=m,ms=3,lw=1,label=l)
a[0].set_ylabel('Median absolute error (%)');a[0].set_ylim(0,10);a[0].legend(frameon=False,fontsize=8);a[1].axhline(80,c='k',ls=':',lw=.8);a[1].set_ylabel('Prices in the 80% band (%)');a[1].set_ylim(50,100)
import matplotlib.dates as d
for q in a: q.xaxis.set_major_locator(d.MonthLocator());q.xaxis.set_major_formatter(d.DateFormatter('%-d %b'));q.spines[['top','right']].set_visible(False)
f.tight_layout();f.savefig(sys.argv[2])
