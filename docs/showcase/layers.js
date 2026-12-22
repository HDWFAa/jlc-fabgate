"use strict";
// Orthographic projection. The long and short edges have fixed axes, with z vertical.
function drawLayers(svg) {
  const array = (n, make) => Array.from({length:n},(_,i)=>make(i)).join("");
  const group = (x,y,s) => '<g transform="translate('+x+' '+y+')">'+s+'</g>';
  const rect = (x,y,w,h,paint,r=0) => '<rect x="'+x+'" y="'+y+'" width="'+w+'" height="'+h+'" rx="'+r+'" fill="'+paint+'"/>';
  const dot = (x,y,r,paint) => '<circle cx="'+x+'" cy="'+y+'" r="'+r+'" fill="'+paint+'"/>';
  const line = (d,color,w=1) => '<path d="'+d+'" fill="none" stroke="'+color+'" stroke-width="'+w+'"/>';
  const gold="url(#gold)", alloy="url(#alloy)", black="url(#black)", ceramic="url(#ceramic)";
  const defs = [
    ["gold","#96621a","#f6bd4b","#ffed9d","#ce8d21"],
    ["alloy","#8995a9","#fafafa","#c0cddd","#f3f7fb"],
    ["black","#4d5666","#333842","#242936","#373f51"],
    ["ceramic","#89603f","#c18f5e","#e2c297","#ae7b4a"],
    ["soldermask","#1659c4","#073ea8","#053087","#09245e"],
    ["core","#dbe7fa","#ebf3ff","#c6d9f3","#a9bfde"]
  ].map(([id,...stops]) => '<linearGradient id="'+id+'" x1="0" y1="0" x2="1" y2=".7">'+stops.map((color,n)=>'<stop offset="'+(n/3)+'" stop-color="'+color+'"/>').join("")+'</linearGradient>').join("");
  function block(x,y,w,h,z,top,face,side,r=0) {
    // Project height back into the board plane before the group transform.
    const dx=z*.749,dy=-z*1.691;
    return group(x,y,'<path d="M0 0L'+dx+' '+dy+'v'+h+'l'+(-dx)+' '+(-dy)+'Z" fill="'+side+'"/>'+
      '<path d="M0 '+h+'l'+dx+' '+dy+'h'+w+'l'+(-dx)+' '+(-dy)+'Z" fill="'+face+'"/>'+
      rect(dx,dy,w,h,top,r));
  }

  const holes = [[19,19],[405,19],[19,210],[405,210]];
  const mounting=holes.map(([x,y])=>dot(x,y,14,gold)+dot(x,y,9,"#8e5b24")+dot(x,y+1.6,7.5,"#f2f7fe")).join("");
  const via=(x,y)=>dot(x,y,3.15,gold)+dot(x,y,1.55,"#2e2537");
  function substrate(index,body) {
    const mid=index===1;
    const edge=mid?"#9cb4d9":"#0e2b68";
    const route=mid?"#cf7532":"#2982e3";
    const track=(d,x,y,tx,ty)=>line(d,mid?"#ffecd4":"#072f83",4.8)+line(d,route,2.6)+via(x,y)+via(tx,ty);
    const tracks=array(11,i=>{
      const y=46+13*i;
      const x=(index===2?68:15)+((i*17)%23);
      const a=(index===2?95:68)-i*(index === 2 ? .35 : 2.1);
      const end=122+2*i,tx=161+(i%2)*5;
      const d="M"+x+" "+y+"H"+a+"l23 23H"+end+"l14 -14H"+tx;
      return track(d,x,y,tx,y+9);
    });
    const surface=rect(0,0,424,229,mid?'url(#core)':'url(#soldermask)',19);
    const fan=array(7,i=>{
      const x=177+i*9;
      return track("M"+x+" 16v22l15 15V88l-9 9v10",x,16,x+6,107)+
        track("M"+(x+15)+" 192v-21l-15 -15v-28",x+15,192,x,128);
    });
    const fringe=array(5,i=>track("M"+(58+i*11)+" 16v9l10 10h7",58+i*11,16,75+i*11,35));
    return '<g id="level'+index+'"><g transform="matrix(1 -.24 .443 .485 48 183)" stroke-linejoin="round" stroke-linecap="round">'+
      array(5,i=>group(-.749*(5-i),1.691*(5-i),rect(0,0,424,229,edge,19)))+
      surface+'<rect x="1" y="1" width="422" height="227" rx="18" fill="none" stroke="'+(mid?'#faffff':'#5099fb')+'" stroke-width="1.6"/>'+
      '<g opacity="'+(index === 0 ? .62 : 1)+'">'+tracks+fringe+'<g transform="translate(424 229) rotate(180)">'+tracks+fringe+'</g>'+fan+'</g>'+
      mounting+body+'</g></g>';
  }

  function passive(x,y,cer=false,vert=false) {
    return group(x,y,'<g transform="rotate('+(vert?90:0)+')">'+
      rect(-2,-2,23,13,"#00173677",2)+rect(-1,0,21,8,alloy,1)+'</g>'+
      (vert? block(-8,0,8,19,3,alloy,"#7e8797","#b4bcc9")+block(-8,4,8,11,3.6,cer?ceramic:black,"#54453c","#4d4946"):
      block(0,0,19,8,3,alloy,"#8991a1","#8792a5")+block(4,0,11,8,3.5,cer?ceramic:black,"#705439","#504333")));
  }
  function chip(x,y,size,count) {
    const pitch=size/count;
    const contacts=array(count,i=>{
      const a=i*pitch+pitch/2;
      return rect(a-pitch*.27,-10,pitch*.54,size+20,alloy,1)+rect(-10,a-pitch*.27,size+20,pitch*.54,alloy,1);
    });
    return group(x,y,rect(-5,-5,size+12,size+12,"#02133099",4)+contacts+
      block(0,0,size,size,size>40?7:5,black,"#111927","#1c2434",3)+
      dot(10,size-18,size>40?3:1.8,"#161d29"));
  }

  // Component coordinates use the local 424 × 229 board plane.
  const header=array(8,i=>group(164+17*i,11,rect(3,0,10,28,alloy,1)+
    block(0,0,16.6,20,14,black,"#141a27","#202638",1.6)+
    group(10.48,-23.68,block(6,8,4,4,20,"#fff3a3","#e8b641","#946111",1))));
  const usb=group(-8,77,rect(6,-8,45,93,alloy,4)+block(0,0,57,77,20,alloy,"#828c9c","#bcc5ce",4)+
    '<path d="M3 9q5 -12 9 -18v65q-4 18-9 22z" fill="#14243c"/>'+line("M8 7v52","#c99533",2));
  const silk='<g stroke="#daebff" stroke-width="1.5" fill="none"><rect x="102" y="199" width="229" height="22"/><rect x="161" y="6" width="142" height="37"/><path d="M161 167h-8v-12m108 0v12h-8M61 119v42H9M208 199v22"/></g>';
  const pins=array(13,i=>dot(111+i*17.5,210,6.2,gold)+dot(111+i*17.5,210,3.25,"#5c3914"));
  const parts=[[54,21],[77,21],[102,24],[128,39],[128,53],[142,81],[135,102],[121,118],[100,83],[67,92],[64,74],[80,57],[105,55],[314,33],[342,27],[367,40],[325,55],[306,69],[283,92],[277,130],[306,120],[308,143],[281,160],[307,170],[396,86],[391,102],[391,119],[375,167],[395,163],
    [65,157],[94,153],[130,154],[140,181],[162,183],[84,180],[207,186],[260,180],[349,198],[374,195]];
  const populated=silk+pins+header+parts.map(([x,y],i)=>passive(x,y,i%3!==0,i%5===2)).join("")+
    chip(165,67,88,16)+chip(73,105,25,4)+chip(332,72,34,4)+chip(346,131,22,3)+
    block(269,97,27,15,5,alloy,"#91877b","#aea398",3)+usb;
  const rear=pins+array(4,i=>array(2,j=>rect(28+18*j,86+16*i,11,9,gold,1)))+
    array(5,i=>rect(301+15*i,62,9,12,gold,1));
  // One SVG group per level. Paint from the back up so that folded layers occlude the traces.
  svg.innerHTML = "<defs>" + defs + "</defs>" +
    substrate(2, rear) + substrate(1, "") + substrate(0, populated);
}
