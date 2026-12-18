/* liquid-figure.js — 液态玻璃「剪影」款的壁纸：虚化的侧面剪影 + 热成像光斑 + 亮处浮出的字符点阵
 *
 * 只负责画，什么时候画由 js/liquid.js 决定。雾、人、光各预绘成一张小图，
 * 每帧只是挪动叠放再放大；字符按亮度取样，隔一帧才换一次。
 */
(() => {
  "use strict";
  const W=448,H=264;
  let art=null;
  function sheet(w=W,h=H){
    const node=document.createElement("canvas");
    node.width=w;node.height=h;
    return node.getContext("2d",{willReadFrequently:true});
  }
  function paint(){
    function glow(c,x,y,w,h,color,angle=0){
      c.save();c.translate(x,y);c.rotate(angle);c.scale(w,h);
      const g=c.createRadialGradient(0,0,0,0,0,1);
      g.addColorStop(0,color);
      g.addColorStop(.36,color.slice(0,7)+"99");
      g.addColorStop(1,color.slice(0,7)+"00");
      c.fillStyle=g;c.fillRect(-1,-1,2,2);c.restore();
    }
    function soften(c,r){
      const layer=sheet();
      layer.filter="blur("+r+"px)";
      layer.drawImage(c.canvas,0,0);
      return layer.canvas;
    }
    const sky=sheet(), body=sheet(), heat=sheet(), mist=sheet();
    sky.fillStyle="#010114";sky.fillRect(0,0,W,H);
    glow(sky,165,90,265,270,"#0f2d50");
    glow(sky,228,162,196,166,"#193a5c");
    glow(sky,53,242,220,125,"#26384f",-.35);
    glow(sky,140,192,109,158,"#364a5a",.55);
    glow(sky,306,153,104,110,"#304859",-.12);
    glow(sky,43,130,116,114,"#020b1e");
    // 原创左侧面。额、鼻、下唇、下颌和肩颈共用一条曲线。
    const profile=new Path2D("M222 268 Q217 235 210 214 Q203 181 224 166 Q248 152 242 141 Q239 135 231 137 C217 140 211 136 213 126 L210 123 L211 118 Q204 116 209 111 L209 108 Q196 107 203 98 L212 84 L210 72 C195 67 205 49 217 41 C239 21 277 23 294 39 Q322 56 311 96 Q309 109 295 124 Q283 147 303 163 Q342 185 346 216 L331 278 Z");
    body.fillStyle="#00000f";body.fill(profile);
    glow(body,268,57,62,44,"#080924",-.3);
    glow(body,253,146,30,22,"#282039",-.4);
    const person=soften(body,7.3);
    glow(mist,165,240,91,90,"#566d74");
    glow(mist,172,224,41,66,"#86998c",.4);
    glow(mist,180,220,27,48,"#93ab9c",.36);
    glow(mist,163,257,55,34,"#78857c");
    const cold=soften(mist,7);
    // 热带从雾里进入颧骨，折向眉弓；冷端在鼻下自然熄灭。
    glow(heat,225,91,93,35,"#b4654a",-.25);
    glow(heat,229,101,76,28,"#d6774c",.19);
    glow(heat,247,94,46,39,"#b5bc58");
    glow(heat,256,102,39,19,"#d7d764",.14);
    glow(heat,264,98,31,13,"#99ccc0");
    glow(heat,244,90,28,24,"#bed054");
    glow(heat,258,66,57,19,"#d88a4e",-.43);
    glow(heat,261,68,45,12,"#cdc963",-.37);
    glow(heat,276,64,26,11,"#9fcabc",-.3);
    glow(heat,246,115,33,14,"#b57551",.45);
    // 热只留在脸上：用剪影裁掉伸到脸外的部分，外面只剩一点余晖，不然像戴了顶帽子
    const halo=soften(heat,9), spill=sheet();
    spill.globalAlpha=.16;spill.drawImage(halo,0,0);
    heat.globalCompositeOperation="destination-in";
    heat.drawImage(soften(body,3),0,0);
    spill.globalAlpha=.9;spill.drawImage(soften(heat,4),0,0);
    const light=spill.canvas;
    let seed=850;
    const random=()=>(seed=seed*16807%2147483647)/2147483647;
    const noise=sheet(256,256),pixels=noise.createImageData(256,256);
    for(let i=0;i<pixels.data.length;i+=4){
      const a=random();
      pixels.data[i]=pixels.data[i+1]=pixels.data[i+2]=a>.52?255:0;
      pixels.data[i+3]=Math.pow(Math.abs(a-.5)*2,3)*28;
    }
    noise.putImageData(pixels,0,0);
    return {sky:sky.canvas,cold,person,light,noise:noise.canvas,
      scene:sheet(),text:document.createElement("canvas"),phase:Array.from({length:W*H},random),frame:0};
  }
  const LETTERS="+*2=t/";

  // 画到任意大小的画布上：按比例铺满，人像的中心落在 focus（占画面宽度的比例）
  function render(ctx,cw,ch,t,focus){
    art||=paint();
    const c=art.scene;
    c.globalAlpha=1;
    c.drawImage(art.sky,0,0);
    const dx=5*Math.sin(t*.36),dy=3*Math.sin(t*.53);
    c.drawImage(art.cold,dx*1.8,Math.sin(t*.28)*5);
    c.drawImage(art.person,dx,dy);
    c.globalAlpha=.92+.07*Math.sin(t*.88);
    c.drawImage(art.light,dx+7*Math.sin(t*.64),dy+4*Math.cos(t*.78));
    c.globalAlpha=1;

    const k=Math.max(cw/W,ch/H)*1.12, ow=W*k, oh=H*k;
    const ox=Math.min(0,Math.max(cw-ow,cw*focus-255*k)), oy=(ch-oh)*.42;
    ctx.imageSmoothingEnabled=true;ctx.imageSmoothingQuality="high";
    ctx.drawImage(c.canvas,ox,oy,ow,oh);

    const m=art.text;
    const resized=m.width!==cw||m.height!==ch;
    if(resized){m.width=cw;m.height=ch;}
    if(resized||art.frame++%2===0){
      const g=m.getContext("2d"), data=c.getImageData(0,0,W,H).data;
      g.clearRect(0,0,cw,ch);
      g.font=(5.5*k).toFixed(1)+'px "WWY Mono",monospace';
      for(let y=7;y<H;y+=5)for(let x=4;x<340;x+=5){
        const i=y*W+x,j=i*4,lum=(data[j]*.28+data[j+1]*.64+data[j+2]*.08)/255;
        if(lum<.335)continue;
        const v=(lum-.335)*2.36,s=art.phase[i];
        const n=Math.floor(v*4.4+1.3*Math.sin(x*.11+y*.077+t*.83)+s*1.65+6)%6;
        g.fillStyle="rgba(255,255,232,"+Math.min(.78,v*v*(.34+s*.71))+")";
        g.fillText(LETTERS[n],ox+x*k,oy+y*k);
      }
    }
    ctx.drawImage(m,0,0);
    ctx.fillStyle=ctx.createPattern(art.noise,"repeat");
    ctx.globalAlpha=.55;ctx.fillRect(0,0,cw,ch);ctx.globalAlpha=1;
  }
  window.LiquidFigure={render};
})();
