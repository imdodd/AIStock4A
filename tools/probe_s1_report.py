# -*- coding: utf-8 -*-
"""S1 阶段优选买点 vs S2 —— 5年验证可视化报告（独立脚本，不改动任何生产代码）"""
import json
import os

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
BACKEND = os.path.join(ROOT, "backend")
RPT = os.path.join(BACKEND, "data", "reports")
ECHARTS = os.path.join(ROOT, ".tmp", "baseline", "prototype", "echarts.min.js")
OUT = os.path.join(RPT, "S1优选买点_vs_S2_5年验证.html")

vs = json.load(open(os.path.join(RPT, "probe_s1_vs_s2.json"), encoding="utf-8"))
rb = json.load(open(os.path.join(RPT, "probe_s1_robust.json"), encoding="utf-8"))

meta = rb["meta"]
detail = rb["detail"]
robust = rb["robust_12"]

# 候选组合：名称 -> (均值, 胜率, 样本, 跑赢S2年份数, pf)
cands = []
for name in ["纯S1", "纯S1+缩量<0.8", "纯S1+缩量+深跌", "纯S1+从S4来",
             "纯S1+深跌(距年线≤-6)", "纯S1+20日转正", "纯S1+放量>1.5", "S1末临界", "S1整体"]:
    r = robust.get(name)
    if not r:
        continue
    cands.append({
        "name": name,
        "avg": r["avg"], "win": r["win"], "n": r["n"],
        "beat": r["beat_s2_years"], "pf": r.get("n") and detail.get(name, {}).get("12月", {}).get("overall", {}).get("pf"),
    })
# S1整体 pf
for c in cands:
    if c["name"] == "S1整体":
        c["pf"] = detail["S1整体"]["12月"]["overall"]["pf"]

s2 = robust.get("S2基准", {})
s2_avg = detail["S2基准(全部)"]["12月"]["overall"]["avg"]
s2_win = detail["S2基准(全部)"]["12月"]["overall"]["win"]

# 特征单调性数据
scan = vs["scans"]
def scan_series(feat):
    out = []
    for b in scan.get(feat, []):
        out.append({"label": str(b.get("label", "")), "avg": b.get("avg", 0),
                    "win": b.get("win", 0), "n": b.get("n", 0)})
    return out

dev = scan_series("距年线偏离%")
mom = scan_series("20日动量%")
vol = scan_series("量比")

# 稳健组合逐年
yearly_names = ["纯S1+缩量+深跌", "纯S1+缩量<0.8", "纯S1+从S4来", "纯S1+20日转正", "S2基准(全部)"]
years = ["2021", "2022", "2023", "2024", "2025"]
yearly = {}
for nm in yearly_names:
    d = detail.get(nm, {}).get("12月", {}).get("by_year", {})
    yearly[nm] = [d.get(y) for y in years]

J = lambda o: json.dumps(o, ensure_ascii=False)

html = f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<title>S1优选买点 vs S2 · 5年验证</title>
<style>
:root{{--bg:#0b0f16;--panel:#141b26;--panel2:#1b2431;--line:#2a3646;--txt:#e6edf3;--sub:#8b9bb0;
--cyan:#22d3ee;--blue:#4f8cff;--purple:#a78bfa;--amber:#fbbf24;--up:#ff5c5c;--down:#26c281;}}
*{{box-sizing:border-box;margin:0;padding:0}}
body{{background:var(--bg);color:var(--txt);font-family:"Microsoft YaHei","PingFang SC",system-ui,sans-serif;
padding:28px 32px;line-height:1.6;font-size:14px}}
.wrap{{max-width:1280px;margin:0 auto}}
h1{{font-size:26px;font-weight:700;letter-spacing:.5px;
background:linear-gradient(90deg,var(--cyan),var(--purple));-webkit-background-clip:text;-webkit-text-fill-color:transparent}}
.sub{{color:var(--sub);font-size:12.5px;margin:8px 0 22px}}
.grid{{display:grid;gap:16px}}
.g2{{grid-template-columns:1fr 1fr}} .g3{{grid-template-columns:repeat(3,1fr)}}
.card{{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:18px 20px}}
.card h3{{font-size:15px;margin-bottom:12px;color:var(--txt);display:flex;align-items:center;gap:8px}}
.card h3::before{{content:"";width:3px;height:14px;background:var(--cyan);border-radius:2px}}
.chart{{width:100%;height:330px}}
.chart-lg{{height:360px}}
table{{width:100%;border-collapse:collapse;font-size:12.5px}}
th,td{{padding:8px 9px;text-align:right;border-bottom:1px solid var(--line)}}
th:first-child,td:first-child{{text-align:left}}
th{{color:var(--sub);font-weight:600;font-size:11.5px;letter-spacing:.3px}}
tr:hover td{{background:var(--panel2)}}
.up{{color:var(--up)}} .down{{color:var(--down)}}
.tag{{display:inline-block;padding:2px 8px;border-radius:20px;font-size:11px;font-weight:600}}
.tag-good{{background:rgba(255,92,92,.14);color:var(--up)}}
.tag-mid{{background:rgba(251,191,36,.14);color:var(--amber)}}
.tag-bad{{background:rgba(38,194,129,.14);color:var(--down)}}
.hero{{display:flex;gap:14px;margin-bottom:18px;flex-wrap:wrap}}
.hero .k{{flex:1;min-width:170px;background:linear-gradient(135deg,var(--panel),var(--panel2));
border:1px solid var(--line);border-radius:12px;padding:16px 18px}}
.hero .k .lb{{color:var(--sub);font-size:12px}}
.hero .k .vl{{font-size:24px;font-weight:700;margin-top:4px}}
.note{{color:var(--sub);font-size:12px;line-height:1.8;background:var(--panel);border:1px solid var(--line);
border-radius:12px;padding:16px 20px;margin-top:18px}}
.note b{{color:var(--amber)}}
.concl{{background:linear-gradient(135deg,rgba(34,211,238,.08),rgba(167,139,250,.08));
border:1px solid var(--line);border-left:3px solid var(--cyan);border-radius:10px;padding:14px 18px;margin-bottom:18px}}
.concl p{{margin:5px 0}} .concl b{{color:var(--cyan)}}
.sec{{margin:22px 0 12px;font-size:17px;font-weight:700;color:var(--txt)}}
</style></head><body><div class="wrap">
<h1>S1 阶段优选买点 vs S2 · 5年验证</h1>
<div class="sub">窗口 {meta['window']} · 全A股 {meta['universe']} 只 · 生成于 {meta['generated_at']} · 收盘价买入 · 无手续费滑点 · 逐日复刻系统阶段引擎</div>

<div class="hero">
<div class="k"><div class="lb">S2 基准 · 12月均收益</div><div class="vl">+{s2_avg}%</div></div>
<div class="k"><div class="lb">S1 整体 · 12月均收益</div><div class="vl up">+{detail['S1整体']['12月']['overall']['avg']}%</div></div>
<div class="k"><div class="lb">最稳健优选组合</div><div class="vl up">+{robust['纯S1+缩量+深跌']['avg']}%</div></div>
<div class="k"><div class="lb">最高收益组合(依赖牛市)</div><div class="vl up">+{robust['纯S1+放量>1.5']['avg']}%</div></div>
</div>

<div class="concl">
<p><b>结论一：</b>S1 整体就略优于 S2 —— 12月均收益 +{detail['S1整体']['12月']['overall']['avg']}% vs +{s2_avg}%，胜率 {detail['S1整体']['12月']['overall']['win']}% vs {s2_win}%。所以"S1 里能挑出比 S2 更好的买点"是成立的。</p>
<p><b>结论二：</b>能稳定跑赢 S2 的，是<b>「纯S1 + 缩量 + 深跌」</b>：12月 +{robust['纯S1+缩量+深跌']['avg']}%、胜率 {robust['纯S1+缩量+深跌']['win']}%、盈亏比 {robust['纯S1+缩量+深跌']['n'] and detail['纯S1+缩量+深跌']['12月']['overall']['pf']}，<b>5年里4年跑赢 S2</b>。逻辑=跌透+卖压枯竭。</p>
<p><b>结论三：</b>均值最高的「+20日转正(+{robust['纯S1+20日转正']['avg']}%)」「+放量(+{robust['纯S1+放量>1.5']['avg']}%)」<b>只有2~3/5年跑赢 S2</b>，几乎全靠 2024 牛市撑起来(单年+51%~+54%)，2021/2023 大幅跑输 —— <b>高均值 ≠ 稳健</b>，别被漂亮数字骗了。</p>
</div>

<div class="sec">一、各候选组合 12月收益 vs S2 基准</div>
<div class="card"><div id="c1" class="chart chart-lg"></div></div>

<div class="sec">二、S1 内部特征单调性（哪些因子真正有效）</div>
<div class="grid g3">
<div class="card"><h3>距年线偏离：跌得越深越好</h3><div id="c2" class="chart"></div></div>
<div class="card"><h3>20日动量：强者恒强</h3><div id="c3" class="chart"></div></div>
<div class="card"><h3>量比：放量/地量两头好</h3><div id="c4" class="chart"></div></div>
</div>

<div class="sec">三、稳健组合逐年表现（12月持有，%）</div>
<div class="card"><table id="ty"><thead><tr><th>组合</th>{''.join(f'<th>{y}</th>' for y in years)}<th>跑赢S2</th></tr></thead><tbody></tbody></table></div>

<div class="note">
<b>口径与风险说明：</b>① 事件独立统计，未对同一股票重复信号做持仓去重；② 仅含当前仍上市股票，存在幸存者偏差；③ 买入=进入阶段确认日收盘价，无手续费/滑点；④ "跑赢S2"指同一年该组合12月均收益高于 S2 全体12月均收益；⑤ 各年份样本量差异大（2021年样本很少），早期年份参考意义有限；⑥ S1 是筑底期、兑现慢，3个月持有普遍不赚钱，12个月才有明显优势；⑦ 历史回测不代表未来，<b>不构成买卖建议</b>。
</div>
</div>
<script>{open(ECHARTS,encoding='utf-8').read()}</script>
<script>
const AX={{axisLine:{{lineStyle:{{color:'#2a3646'}}}},axisLabel:{{color:'#8b9bb0',fontSize:11}},
 splitLine:{{lineStyle:{{color:'#1b2431'}}}}}};
const tip={{trigger:'axis',backgroundColor:'#141b26',borderColor:'#2a3646',textStyle:{{color:'#e6edf3'}}}};
function mk(id,opt){{const c=echarts.init(document.getElementById(id),null,{{renderer:'canvas'}});c.setOption(opt);return c}}

const C={J(cands)};
mk('c1',{{
 tooltip:tip,grid:{{left:110,right:50,top:20,bottom:40}},
 xAxis:{{type:'value',name:'12月均收益 %',nameTextStyle:{{color:'#8b9bb0'}},...AX}},
 yAxis:{{type:'category',data:C.map(x=>x.name),...AX,axisLabel:{{color:'#e6edf3',fontSize:11.5}}}},
 series:[
  {{name:'均收益',type:'bar',data:C.map((x,i)=>({{value:x.avg,itemStyle:{{color:x.name==='S1整体'?'#4f8cff':(x.beat>=4?'#ff5c5c':x.beat>=3?'#fbbf24':'#26c281'),borderRadius:[0,4,4,0]}}}})),
   label:{{show:true,position:'right',color:'#e6edf3',fontSize:11,formatter:p=>'+'+p.value+'%'}}}},
 ],
 graphic:[{{type:'line',shape:{{x1:0,y1:0,x2:0,y2:0}},silent:true}}]
}});
// S2基准竖线
const c1=echarts.getInstanceByDom(document.getElementById('c1'));
c1.setOption({{series:[{{markLine:{{silent:true,symbol:'none',lineStyle:{{color:'#a78bfa',type:'dashed'}},
 label:{{formatter:'S2基准 '+{J(s2_avg)}+'%',color:'#a78bfa',position:'end'}},
 data:[{{xAxis:{J(s2_avg)}}}]}}]}});

function barOpt(data,color){{
 return {{tooltip:tip,grid:{{left:70,right:20,top:20,bottom:45}},
  xAxis:{{type:'category',data:data.map(d=>d.label),...AX,axisLabel:{{color:'#8b9bb0',fontSize:10,interval:0,rotate:data.some(d=>d.label.length>5)?20:0}}}},
  yAxis:{{type:'value',name:'%',...AX}},
  series:[{{type:'bar',data:data.map((d,i)=>({{value:d.avg,itemStyle:{{color:color[i%color.length],borderRadius:[4,4,0,0]}}}})],
   label:{{show:true,position:'top',color:'#e6edf3',fontSize:10,formatter:p=>p.value+'%'}}}}]}};
}}
mk('c2',barOpt({J(dev)},['#26c281','#4f8cff','#a78bfa','#ff5c5c']));
mk('c3',barOpt({J(mom)},['#a78bfa','#4f8cff','#26c281','#ff5c5c']));
mk('c4',barOpt({J(vol)},['#22d3ee','#4f8cff','#a78bfa','#ff5c5c']));

const Y={J(yearly)};
const tb=document.querySelector('#ty tbody');
Y['S2基准(全部)']=Y['S2基准(全部)']; // placeholder guard
const order=['纯S1+缩量+深跌','纯S1+缩量<0.8','纯S1+从S4来','纯S1+20日转正','S2基准(全部)'];
order.forEach(nm=>{{
 const vals=Y[nm]||[]; const s2v=Y['S2基准(全部)']||[];
 let beat=0; const tds=vals.map((v,i)=>{{
   if(v==null) return '<td style="color:#5b6b80">-</td>';
   const cls=v>=0?'up':'down';
   const bs=s2v[i];
   const better=bs!=null&&v>bs; if(better)beat++;
   return `<td class="${{cls}}">${{v>0?'+':''}}${{v}}%${{better?' ▲':''}}</td>`;
 }}).join('');
 const kk=nm==='S2基准(全部)'?'tag-mid':(beat>=4?'tag-good':beat>=3?'tag-mid':'tag-bad');
 const tag=nm==='S2基准(全部)'?'基准':`${{beat}}/5`;
 tb.innerHTML+=`<tr><td>${{nm}}</td>${{tds}}<td><span class="tag ${{kk}}">${{tag}}</span></td></tr>`;
}});
</script></body></html>"""

os.makedirs(RPT, exist_ok=True)
with open(OUT, "w", encoding="utf-8") as f:
    f.write(html)
print("报告已生成:", OUT)
