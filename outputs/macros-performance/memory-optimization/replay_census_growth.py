"""Compare the Census growth transform with the original merge implementation offline."""
import argparse,ast,hashlib,json,resource,subprocess,sys,time
from pathlib import Path
ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT))
import census_etl as etl
np,pd=etl.np,etl.pd
p=argparse.ArgumentParser(description=__doc__);p.add_argument('version',choices=['before','after']);p.add_argument('--output',type=Path,required=True);args=p.parse_args()
code=Path(__file__).with_name('census_growth_before.py').read_text() if args.version=='before' else (ROOT/'census_etl.py').read_text()
node=next(n for n in ast.parse(code).body if isinstance(n,ast.FunctionDef) and n.name=='add_changes')
source=ast.get_source_segment(code,node);namespace=dict(vars(etl));exec(compile(ast.Module(body=[node],type_ignores=[]),'growth_snapshot','exec'),namespace)
ns,nm=300,2000;n=ns*nm
frame=pd.DataFrame({'category_code':np.repeat([f'C{i:04d}' for i in range(ns)],nm),'measure_code':'SM','geo_code':'US','seasonally_adjusted':0,'measure_kind':'value','unit':'MLN$','period_date':np.tile(pd.date_range('1850-01-01',periods=nm,freq='MS').date,ns),'value':np.arange(n,dtype=float)+100})
started=time.perf_counter();out=namespace['add_changes'](frame,'M');elapsed=time.perf_counter()-started
peak=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/(1048576 if sys.platform=='darwin' else 1024)
result={'scope':'Census growth transform only; synthetic600000rows,300series,2000months; noDB/network','version':args.version,'rows':len(out),'seconds':elapsed,'process_peak_rss_mib':peak,'function_sha256':hashlib.sha256(source.encode()).hexdigest(),'output_sha256':hashlib.sha256(pd.util.hash_pandas_object(out,index=True).to_numpy().tobytes()).hexdigest(),'growth_sha256':hashlib.sha256(pd.util.hash_pandas_object(out[['yoy_pct','pop_pct']],index=True).to_numpy().tobytes()).hexdigest()}
args.output.write_text(json.dumps(result,indent=2)+'\n');print(json.dumps(result))
