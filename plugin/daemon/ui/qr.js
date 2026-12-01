// ---- QR codes ------------------------------------------------------------------------------------------------------
// PL.qr(text): an <svg> QR code of text (byte mode, error correction level M, versions 1-10: up to 213 bytes), dark on
// white with its quiet zone, so a phone's camera reads it in either theme. Built here because the page loads nothing
// from elsewhere. The method follows the QR standard (ISO/IEC 18004) as Project Nayuki's qrcodegen lays it out.
(()=>{
// Level M, by version (index 0 unused): error correction codewords per block, and the number of blocks.
const ECC=[-1,10,16,26,18,24,16,18,22,22,26],BLOCKS=[-1,1,1,1,2,2,4,4,4,5,5];
const rawModules=v=>{let r=(16*v+128)*v+64;if(v>=2){const n=Math.floor(v/7)+2;r-=(25*n-10)*n-55;if(v>=7)r-=36}return r};
const dataCodewords=v=>Math.floor(rawModules(v)/8)-ECC[v]*BLOCKS[v];
const mul=(x,y)=>{let z=0;for(let i=7;i>=0;i--){z=(z<<1)^((z>>>7)*0x11D);z^=((y>>>i)&1)*x}return z&0xFF};
function rsDivisor(deg){const r=new Array(deg).fill(0);r[deg-1]=1;let root=1;
  for(let i=0;i<deg;i++){for(let j=0;j<r.length;j++){r[j]=mul(r[j],root);if(j+1<r.length)r[j]^=r[j+1]}root=mul(root,2)}return r}
function rsRemainder(data,div){const r=div.map(()=>0);
  for(const b of data){const f=b^r.shift();r.push(0);div.forEach((c,i)=>{r[i]^=mul(c,f)})}return r}
function encode(text){
  const bytes=[...new TextEncoder().encode(String(text))];
  let v=1;while(v<=10&&4+(v<10?8:16)+bytes.length*8>dataCodewords(v)*8)v++;
  if(v>10)throw new Error('too long for a QR code here');
  // The data: byte mode, its length, the bytes, a terminator, then padding to the version's capacity.
  const bits=[],put=(val,n)=>{for(let i=n-1;i>=0;i--)bits.push((val>>>i)&1)};
  put(4,4);put(bytes.length,v<10?8:16);bytes.forEach(b=>put(b,8));
  const cap=dataCodewords(v)*8;put(0,Math.min(4,cap-bits.length));put(0,(8-bits.length%8)%8);
  for(let p=0xEC;bits.length<cap;p^=0xEC^0x11)put(p,8);
  const data=[];for(let i=0;i<bits.length;i+=8)data.push(bits.slice(i,i+8).reduce((a,b)=>a<<1|b,0));
  // Split into blocks, add each one's error correction, and interleave.
  const nb=BLOCKS[v],el=ECC[v],raw=Math.floor(rawModules(v)/8),nShort=nb-raw%nb,shortLen=Math.floor(raw/nb),div=rsDivisor(el);
  const blocks=[];for(let i=0,k=0;i<nb;i++){const d=data.slice(k,k+shortLen-el+(i<nShort?0:1));k+=d.length;
    const e=rsRemainder(d,div);if(i<nShort)d.push(0);blocks.push(d.concat(e))}
  const all=[];for(let i=0;i<blocks[0].length;i++)blocks.forEach((b,j)=>{if(i!==shortLen-el||j>=nShort)all.push(b[i])});
  // The grid: function patterns first, then the data, then the best mask.
  const size=v*4+17,m=[...Array(size)].map(()=>Array(size).fill(false)),fn=[...Array(size)].map(()=>Array(size).fill(false));
  const set=(x,y,dark)=>{m[y][x]=dark;fn[y][x]=true};
  for(let i=0;i<size;i++){set(6,i,i%2===0);set(i,6,i%2===0)}
  for(const [cx,cy] of [[3,3],[size-4,3],[3,size-4]])for(let dy=-4;dy<=4;dy++)for(let dx=-4;dx<=4;dx++){
    const d=Math.max(Math.abs(dx),Math.abs(dy)),x=cx+dx,y=cy+dy;if(x>=0&&x<size&&y>=0&&y<size)set(x,y,d!==2&&d!==4)}
  if(v>1){const n=Math.floor(v/7)+2,step=Math.ceil((v*4+4)/(n*2-2))*2,pos=[6];for(let p=size-7;pos.length<n;p-=step)pos.splice(1,0,p);
    pos.forEach((a,i)=>pos.forEach((b,j)=>{if(i===0&&j===0||i===0&&j===n-1||i===n-1&&j===0)return;
      for(let dy=-2;dy<=2;dy++)for(let dx=-2;dx<=2;dx++)set(a+dx,b+dy,Math.max(Math.abs(dx),Math.abs(dy))!==1)}))}
  const format=mask=>{const d=0<<3|mask;let r=d;for(let i=0;i<10;i++)r=(r<<1)^((r>>>9)*0x537);const b=(d<<10|r)^0x5412,bit=i=>((b>>>i)&1)===1;
    for(let i=0;i<=5;i++)set(8,i,bit(i));set(8,7,bit(6));set(8,8,bit(7));set(7,8,bit(8));for(let i=9;i<15;i++)set(14-i,8,bit(i));
    for(let i=0;i<8;i++)set(size-1-i,8,bit(i));for(let i=8;i<15;i++)set(8,size-15+i,bit(i));set(8,size-8,true)};
  format(0);
  if(v>=7){let r=v;for(let i=0;i<12;i++)r=(r<<1)^((r>>>11)*0x1F25);const b=v<<12|r;
    for(let i=0;i<18;i++){const dark=((b>>>i)&1)===1,a=size-11+i%3,c=Math.floor(i/3);set(a,c,dark);set(c,a,dark)}}
  let n=0;for(let right=size-1;right>=1;right-=2){if(right===6)right=5;
    for(let vert=0;vert<size;vert++)for(let j=0;j<2;j++){const x=right-j,up=((right+1)&2)===0,y=up?size-1-vert:vert;
      if(!fn[y][x]&&n<all.length*8){m[y][x]=((all[n>>>3]>>>(7-(n&7)))&1)===1;n++}}}
  const MASKS=[(x,y)=>(x+y)%2===0,(x,y)=>y%2===0,x=>x%3===0,(x,y)=>(x+y)%3===0,(x,y)=>(Math.floor(x/3)+Math.floor(y/2))%2===0,
    (x,y)=>x*y%2+x*y%3===0,(x,y)=>(x*y%2+x*y%3)%2===0,(x,y)=>((x+y)%2+x*y%3)%2===0];
  const apply=k=>{for(let y=0;y<size;y++)for(let x=0;x<size;x++)if(!fn[y][x]&&MASKS[k](x,y))m[y][x]=!m[y][x]};
  // A simple penalty (runs, 2x2 blocks, balance) picks the mask; any mask reads, this one reads best.
  const penalty=()=>{let p=0,dark=0;
    for(let a=0;a<size;a++)for(const row of [true,false]){let run=1;for(let b=1;b<size;b++){const c=row?m[a][b]:m[b][a],q=row?m[a][b-1]:m[b-1][a];
      if(c===q){run++;if(run===5)p+=3;else if(run>5)p++}else run=1}}
    for(let y=0;y<size;y++)for(let x=0;x<size;x++){if(m[y][x])dark++;
      if(x<size-1&&y<size-1&&m[y][x]===m[y][x+1]&&m[y][x]===m[y+1][x]&&m[y][x]===m[y+1][x+1])p+=3}
    return p+Math.floor(Math.abs(dark*20-size*size*10)/(size*size))*10};
  let best=0,low=Infinity;for(let k=0;k<8;k++){apply(k);format(k);const p=penalty();if(p<low){low=p;best=k}apply(k)}
  apply(best);format(best);return m}
PL.qrMatrix=encode;
PL.qr=(text,{label='QR code'}={})=>{const m=encode(text),q=4,n=m.length+q*2;let d='';
  m.forEach((row,y)=>row.forEach((dark,x)=>{if(dark)d+=`M${x+q} ${y+q}h1v1h-1z`}));
  return `<svg class="qr" viewBox="0 0 ${n} ${n}" role="img" aria-label="${esc(label)}" shape-rendering="crispEdges"><rect width="${n}" height="${n}" fill="#fff"/><path d="${d}" fill="#000"/></svg>`};
})();
