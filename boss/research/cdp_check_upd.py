import re
P="/workspace/boss/debug/cdp_speed.py"; s=open(P).read()
old="""  if(c.scrollWidth>c.clientWidth+1&&getComputedStyle(c).textOverflow!=='ellipsis'&&getComputedStyle(c).overflow==='hidden')o.issues.push(['h-clip',c.id||c.className,c.textContent.slice(0,40)]);});});"""
new="""  const cs=getComputedStyle(c);if(c.scrollWidth>c.clientWidth+1&&cs.textOverflow!=='ellipsis'&&cs.display!=='inline')o.issues.push(['h-overflow',c.id||c.className,c.textContent.slice(0,40),c.scrollWidth,c.clientWidth]);
  let a=c.parentElement;while(a&&!a.classList.contains('panel')){const ab=R(a),acs=getComputedStyle(a);if(acs.overflow==='hidden'&&(r.right>ab.right+1||r.bottom>ab.bottom+1)&&cs.textOverflow!=='ellipsis')o.issues.push(['clipped-by',a.id||a.className,c.id||c.className,c.textContent.slice(0,30)]);a=a.parentElement;}});});"""
assert s.count(old)==1; s=s.replace(old,new); open(P,"w").write(s); print("check updated")