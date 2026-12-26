import json,re,sys,datetime as dt,matplotlib
matplotlib.use('Agg');import matplotlib.pyplot as plt,matplotlib.dates as md
o=[r for r in json.loads(re.search(r'^OUT (.*)$',open(sys.argv[1]).read(),re.M).group(1)) if r[1]]
t=[dt.datetime.fromisoformat(r[1]) for r in o];pre=[i for i in range(len(o)) if o[i][0]<232];post=[i for i in range(len(o)) if o[i][0]>=232]
plt.rcParams.update({'font.size':8.5,'font.family':'serif'})
f,a=plt.subplots(1,2,figsize=(6.9,2.55))
for ax,off,live,yl in((a[0],7,5,'Median absolute error (%)'),(a[1],8,6,'Prices inside the 80% band (%)')):
    for k,c,m,l in((off,'#1f4e9c','o','Offline test'),(live,'#b22222','s','First three days live')):
        for g in(pre[:7],pre[7:],post): ax.plot([t[i] for i in g],[o[i][k] for i in g],color=c,marker=m,ms=3.2,lw=1.1,label=l if g is post else None)
    ax.axvline(dt.datetime(2026,12,23,8),color='#777',ls=':',lw=.9);ax.set_ylabel(yl);ax.set_ylim(0,None if ax is a[0] else 100)
    ax.xaxis.set_major_locator(md.MonthLocator());ax.xaxis.set_major_formatter(md.DateFormatter('1 %b'));ax.spines[['top','right']].set_visible(False)
a[1].axhline(80,color='#777',ls='--',lw=.7);a[0].legend(frameon=False,fontsize=7.5,loc='upper left')
a[0].text(dt.datetime(2026,12,22),33.5,'fix',ha='right',fontsize=7.5,color='#555');a[0].set_ylim(0,35)
f.tight_layout();f.savefig('figures/offline_vs_live.pdf');f.savefig('f.png',dpi=130)
