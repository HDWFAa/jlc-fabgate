"use strict";

// Fixture 6 illustrations. Keep the SVG helpers local to this set of scenes.
function createDfmScenes(viewer) {
  // All coordinates refer to a 720 × 420 explanatory viewport.
  const mint = "#60e6cc", orange = "#ff926c", gold = "#ffce75", dim = "#778fb3", sky = "#87b8ff";
  const smooth = (n, a, b) => ease(step(n, a, b));
  const power = record => record.power_nets.find(net => net.net === "+5V");
  const capacity = (net, temp) => net["max_current_dt" + temp + "_a"];
  // Round saved thousandths consistently, including 2.905 A and its +0.905 A margin.
  const two = new Intl.NumberFormat("en-US", {minimumFractionDigits:2,maximumFractionDigits:2}).format;
  const repeat = (n,f) => Array.from({length:n},(_,i)=>f(i)).join("");
  const group = (x,y,s,alpha=1) => '<g transform="translate('+x+' '+y+')" opacity="'+alpha+'">'+s+'</g>';
  const text = s => String(s).replaceAll("&", "&amp;").replaceAll("<", "&lt;");
  const label = (x,y,s,c="",color="") => '<text x="'+x+'" y="'+y+'" class="'+c+'" style="color:'+color+'">'+text(s)+'</text>';
  const box = (x,y,w,h,fill,r=0,stroke="none",sw=1) => '<rect x="'+x+'" y="'+y+'" width="'+w+'" height="'+h+'" rx="'+r+'" fill="'+fill+'" stroke="'+stroke+'" stroke-width="'+sw+'"/>';
  const dot = (x,y,r,fill,stroke="none",sw=1) => '<circle cx="'+x+'" cy="'+y+'" r="'+r+'" fill="'+fill+'" stroke="'+stroke+'" stroke-width="'+sw+'"/>';
  const path = (d,c,w=1,attr="") => '<path d="'+d+'" fill="none" stroke="'+c+'" stroke-width="'+w+'" '+attr+'/>';
  const trace = (d,c,w,p) => p>0 ? path(d,c,w,'pathLength="1" stroke-dasharray="1" stroke-dashoffset="'+(1-p)+'"') : "";
  const segment = (x,y,a,b,c,w=1,attr="") => path('M'+x+' '+y+'L'+a+' '+b,c,w,attr);
  const dashed = 'stroke-dasharray="6 7"';
  const tick = (x,y,c,p) => trace('M'+(x-11)+' '+y+'l7 7 15-16',c,4,p);
  function halo(x,y,c,p,r=10){
    return group(x,y,dot(0,0,r+18*(1-p),"none",c,2)+dot(0,0,r+8,"none",c+"80",1.6),p);
  }

  // Leaders outside the dimension leave very small gaps readable.
  function dimension(x,top,bottom,c,p){
    const a=15*(1-p);
    return group(0,0,
      segment(x,top-23-a,x,bottom+23+a,c,2)+
      path('M'+(x-5)+' '+(top-9-a)+'l5 9 5-9M'+(x-5)+' '+(bottom+9+a)+'l5 -9 5 9',c,2.6),p);
  }
  function drawEdge(t,after,{before,current}){
    const edge=337, scale=157, size=80, center=286;
    const z=after ? smooth(t,.02,.36):0;
    const limit=before.findings[0].evidence.min_required_mm;
    const offset=edge-limit*scale;
    const orig=edge-scale*before.min_clearance_mm;
    const shift = current.min_clearance_mm - before.min_clearance_mm;
    const foot = orig - scale * shift * z;
    const top=foot-size, c=after ? mint:orange;
    const sweep=after ? 1:smooth(t,.015,.26), measure=smooth(t,after ? .36:.22,after ? .62:.52);
    const focus=smooth(t,.47,.70);
    const labels=[before.findings[0].target,before.findings[1].target];
    const pads=(y,ghost=false)=>repeat(2,i=>{
      const x=center+(i-.5)*160;
      return ghost?box(x-40,y,80,80,"#f6b65610",5,"#ffcd7955",1.5):
        box(x-40,y,80,80,"url(#solder)",5,"#ffeeb7",2)+label(x,y+47,labels[i],"paper bold");
    });
    return box(44,33,632,edge-33,"#1c386a63",0,"#4569a24d")+
      box(44,offset,632*sweep,edge-offset,"#f5764d16")+box(44,offset,632*sweep,edge-offset,"url(#cut)")+
      segment(44,edge,676,edge,sky,4)+
      repeat(23,i=>segment(52+28*i,edge+2,52+28*i,edge+(i%5===0?14:7),"#6082af",1.4))+
      label(44,389,"板边","left bold",sky)+label(676,389,"红线 "+two(limit)+" mm","right",orange)+
      segment(44,offset,44+632*sweep,offset,orange,2.3,dashed)+
      (after ? group(0,0,pads(orig-size,true),.78*z):"")+
      segment(206,33,206,top+26,"#70dace",13)+
      segment(366,foot-40,676,foot-40,"#6a9ce2",15)+
      pads(top)+
      (after ? group(0,0,
        trace("M110 207V117m-10 10 10-10 10 10",mint,3,step(z,0,.8))+
        label(110,242,"间距净增","bold",mint)+label(110,270,"+"+two(shift)+" mm","sm bold",mint),z):
        repeat(2,i=>group(0,0,box(160+i*160,top-6,92,92,"none",5,c,2.7),focus)))+
      group(0,0,segment(408,foot,536,foot,c,2)+segment(464,edge,536,edge,c,2),measure)+
      dimension(501,foot,edge,c,measure)+
      group(0,0,label(669,after ? 256:310,two(current.min_clearance_mm)+" mm","right big ink",c),focus)+
      group(0,0,label(564,80,after ? "间距足够":"间距不足","bold",c),focus);
  }

  function drawOutline(t,after,{before,current}){
    const {open_endpoints:pts,snap_tolerance_mm:tol}=before.findings[0].evidence;
    const delta=Math.abs(pts[0].y_mm-pts[1].y_mm);
    const c=after ? mint:orange;
    const run=step(t,.015,.5), focus=smooth(t,.45,.63);
    const left=53,right=353,y=327,gap=delta*6;
    const outline="M353 327H53V87H353V"+(y-gap);

    const length=1080-gap;
    const d=length*run;
    const x=d<300?right-d:d<540?left:d<840?left+d-540:right;
    const h=d<300?y:d<540?y-d+300:d<840?87:87+d-840;
    const close=after ? smooth(t,.45,.7):0;
    const start=150, end=250;
    const zoomTop=start+(end-start)*close;
    const pulse=smooth(t,.63,.83);
    return box(53,87,300,240,"#203a705e")+
      path("M53 72V48M353 72V48M53 60H353M47 66l12-12M347 66l12-12",dim,1.5)+
      label(203,48,"50.00 mm","mute sm")+
      group(0,0,segment(34,87,34,327,dim,1.6)+path("M26 87H42M26 327H42",dim,1.6)+
        '<text class="mute sm ink" transform="translate(39 207) rotate(-90)">40.00 mm</text>')+
      path(outline,"#5c79ac",4)+trace(outline,"#7facef",5,run)+
      (run<1?dot(x,h,12,"#75c9ff37")+dot(x,h,6,"#ebfaff",sky,3):"")+
      segment(right,y-gap,right,y-gap+gap*close,c,4)+
      group(0,0,dot(right,y-gap+gap*close,4,c)+dot(right,y,4,c)+halo(right,y-6,c,focus,15)+
        path("M367 305 431 174M375 334 500 308",dim,1.7,dashed),focus)+
      label(203,197,after ? "4 段板框":"轮廓检查","mute")+
      group(0,0,label(203,242,after ? current.findings[0].evidence.loop_count+" 个闭合环":"2 个悬空端点","big",c),pulse)+
      dot(548,203,122,"#101d33","#7397c7",2)+dot(548,203,115,"url(#grid)")+
      path("M455 250H535M535 94V150",sky,6)+
      (after ? segment(535,start,535,zoomTop,mint,6):"")+
      (!after ? segment(535,150,535,250,orange,2,dashed):"")+
      dot(535,zoomTop,7,c,"#fff",2)+dot(535,end,7,c,"#fff",2)+
      (after ? halo(535,250,mint,pulse,16)+group(584,194,tick(0,0,mint,pulse)):
        dimension(584,150,250,c,focus)+
        group(0,0,path("M547 150H601M547 250H601",c,1.7),focus))+
      group(0,0,label(548,303,after ? "已闭合":two(delta)+" mm","big",c),pulse)+
      label(548,57,"右下角放大","mute")+
      label(203,385,"闭合容差 "+two(tol)+" mm","mute sm")+
      label(548,385,after ? "端点重合":"缺口超出容差","bold",c);
  }

  // Only the +5V net has a declared current. The bar uses the saved estimates.
  function drawPower(t,after,{before,current,temp}){
    const data=power(current), old=power(before);
    const target=data.declared_current_a, amps=capacity(data,temp);
    const c=after ? mint:orange, change=after ? smooth(t,.025,.33):0;
    const w=1.22*(old.min_width_mil+change*(data.min_width_mil-old.min_width_mil));
    const measure=smooth(t,.27,.49), reveal=smooth(t,.66,.82);
    const run=step(t,.05,.59), progress=smooth(t,.23,.72);
    const x0=60, wA=200, gy=315, marker=x0+wA*target;
    const y=129, route="M110 190V129H610V69";
    const light=run*621;
    const px=110+Math.max(0,Math.min(light-61,500)), py=y+Math.max(0,61-light)-Math.max(0,light-561);
    return path(route,"#3e6490",w+4)+path(route,"#5486b8",w)+
      trace(route,c,w,run)+
      box(71,158,78,64,"url(#solder)",4,"#ffefb8",2)+label(110,197,"J1.1","paper bold")+
      box(571,37,78,64,"url(#solder)",4,"#ffefb8",2)+label(610,77,"R1.2","paper bold")+
      (run>0&&run<1?dot(px,py,12,c+"44")+dot(px,py,5,"white",c,2):"")+
      label(93,66,"+5V","big",gold)+
      group(0,0,path("M321 "+(y-w/2)+"h78M321 "+(y+w/2)+"h78","#edf7ff",1.8)+
         dimension(360,y-w/2,y+w/2,"#eef9ff",measure)+
         label(360,68,data.min_width_mil+" mil","big",c),measure)+
      label(660,210,"IPC-2221   /   ΔT "+temp+" °C","sm right mute")+
      segment(60,245,660,245,"#415e83",1.1)+
      label(60,286,"估算载流","left light")+
      group(0,0,label(180,287,two(amps)+" A","left big",c),reveal)+
      label(marker,286,"目标 "+two(target)+" A","bold light")+
      box(x0,gy-9,wA*3,18,"#304969",5)+
      box(x0,gy-9,wA*amps*progress,18,c,4)+
      segment(marker,gy-17,marker,gy+17,"white",3)+
      repeat(31,i=>segment(x0+i*20,338,x0+i*20,i%5?343:349,dim,1.4))+
      repeat(7,i=>label(x0+i*100,375,(i/2).toFixed(1),"mute sm"));
  }

  // Pairs grouped by neighbourhood, from the fixture 6 before/after grid queries.
  // Key 0/1: first/second pad, key 2/3: +5V or signal track / ground track.
  const groupNames=["J1","U1","R1"];
  const candidates=[
    [0,0,1,"J1.1 焊盘","J1.2 焊盘"],
    [0,0,3,"J1.1 焊盘","GND 走线"],
    [0,2,1,"+5V 走线","J1.2 焊盘"],
    [0,2,3,"+5V 走线","GND 走线"],
    [1,0,1,"U1.1 焊盘","U1.2 焊盘"],
    [1,2,1,"信号走线","U1.2 焊盘"],
    [2,0,3,"R1.1 焊盘","+5V 走线"],
    [2,2,3,"信号走线","+5V 走线"]
  ];
  function drawPairs(t,after,{current}){
    const total=current.checked_pairs;
    const pairs=candidates.slice(0,total);
    const z=step(t,.045,.82)*total, i=Math.floor(z);
    const active=pairs[i], done=i===total;
    const pulse=Math.sin((z-i)*Math.PI);
    const added=after ? smooth(t,.01,.3):0;
    const pad=(x,active)=>box(x-23,136,46,46,"url(#solder)",4,active?mint:"#ffe4b0",active?5:1.6)+
      (active?box(x-29,130,58,58,"none",6,mint,2):"");
    const line=(d,w,on)=>path(d,on?mint:"#75a9ef",w);
    return repeat(3,k=>{
      const highlighted = id=>active&&k===active[0]&&(id===active[1]||id===active[2]);
      const here=pairs.map((row,index)=>row[0]===k?index:-1).filter(n=>n!==-1);
      const count=here.length;
      const on=active&&k===active[0];
      const complete=count&&i>here[count-1];
      const col=on?mint:dim;
      let wires="";
      if(k===0){
        wires=line("M58 159V84",8+added*29,highlighted(2))+line("M150 159h44",15+added*22,highlighted(3));
      }else if(k===1){
        wires=line("M58 159V84h124",12,highlighted(2));
      }else{
        wires=line("M58 159V84H16",12,highlighted(2))+line("M150 159v65",8+added*29,highlighted(3));
        if(after)wires+=path("M58 84H193","#75a9ef",12);
      }
      return group(25+231*k,0,
        label(104,45,groupNames[k],"big",on?mint:"#e5eefe")+
        box(0,61,208,185,on?"#19475e70":"#17396366",7,on?mint:"#49688f",on?2.3:1.5)+
        box(0,61,208,185,"url(#grid)",7)+
        wires+pad(58,highlighted(0))+pad(150,highlighted(1))+
        (on?group(0,0,box(5,66,198,175,"none",6,mint,1.6),pulse*.55):"")+
        (count?here.map((n,j)=>{
          const x=104+32*(j-(count-1)/2);
          return dot(x,274,10,n<i?"#156054":"#263e60",n<=i?mint:dim,1.5)+
            (n<i?path("M"+(x-5)+" 274l3 3 7-7",mint,2):n===i?dot(x,274,3+2*pulse,mint):"");
        }).join(""):label(104,281,"—","mute"))+
        label(104,316,after&&k===2?"新增 "+count+" 对":count+" 对候选","bold",complete?mint:col)
      );
    })+
    segment(36,338,684,338,"#425b7e",1.5)+
    (done?group(0,0,tick(120,378,mint,smooth(t,.82,.92))+
       label(376,386,total+" 对已核查，未发现冲突","bold",mint)):
       label(359,386,(i+1)+" / "+total+"    "+active[3]+"  ×  "+active[4],"light"));
  }

  // Duration is in milliseconds per sample. Each reading compares the same
  // field from the two saved reports, even when the view is paused mid-frame.
  return {
    "DFM-01": {
      name: "焊盘与板边", duration: 3200, draw: drawEdge,
      metric: "最近距离", reading: rule => two(rule.min_clearance_mm) + " mm"
    },
    "DFM-02": {
      name: "板框闭合", duration: 3350, draw: drawOutline,
      metric: "悬空端点", reading: rule => (rule.findings[0].evidence.open_endpoints?.length ?? 0) + " 个"
    },
    "DFM-03": {
      name: "允许温升", duration: 3350, draw: drawPower,
      metric: "载流余量", reading(rule, temp) {
        const margin = power(rule)["margin_dt" + temp + "_a"];
        return (margin >= 0 ? "+" : "") + two(margin) + " A";
      }
    },
    "DFM-04": {
      name: "信号连通", duration: 2900, draw: traceRenderer(viewer),
      metric: "已布通网络", reading: rule => rule.routed_net_count + " / " + rule.total_net_count
    },
    "DFM-05": {
      name: "异网铜距", duration: 6000, draw: drawPairs,
      metric: "异网候选", reading: rule => rule.checked_pairs + " 对"
    }
  };
}
