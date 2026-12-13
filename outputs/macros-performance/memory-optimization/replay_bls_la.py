"""Replay cached published BLS LA files offline, preserving per-series history.

No database, SMTP, scheduling or live warehouse operations are used. Source
cache SHA256 values and baseline module are recorded in the output artifacts.
"""
import argparse,hashlib,importlib.util,json,os,platform,resource,socket,sys,time
from pathlib import Path
ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT))
socket.socket.connect=lambda *a,**k:(_ for _ in()).throw(AssertionError('network blocked during cached replay'))
socket.create_connection=socket.socket.connect
p=argparse.ArgumentParser(description=__doc__)
p.add_argument('version',choices=['before','after']);p.add_argument('--chunk-rows',type=int,default=50000);p.add_argument('--manifest',type=Path,default=Path(__file__).with_name('la-cache-manifest.json'));p.add_argument('--output',type=Path,required=True);args=p.parse_args()
if args.version=='before':
 path=Path(__file__).with_name('bls_before_snapshot.py')
 spec=importlib.util.spec_from_file_location('bls_before_replay',path);etl=importlib.util.module_from_spec(spec);sys.modules[spec.name]=etl;spec.loader.exec_module(etl)
else:
 import bls_etl as etl
 path=Path(etl.__file__)
from bounded_observations import ObservationPartitions
np,pd=etl.np,etl.pd
manifest=json.loads(args.manifest.read_text());folder=Path(manifest['cache_directory']);code='la'
for item in manifest['files']:
 assert (folder/item['name']).stat().st_size==item['bytes'], 'cached source changed'
class EmptyCursor:
 def execute(self,*args): pass
 def fetchall(self): return []

def digest(frame,columns):
 return hashlib.sha256(pd.util.hash_pandas_object(frame[columns],index=False).to_numpy(dtype=np.uint64).tobytes()).hexdigest()
canonical=etl.OBSERVATION_COLUMNS+['series_id','key','yoy_pct','pop_pct']
series_digests={}
def record_series_digests(frame,chunks):
 if frame.empty:return
 values=frame.series_id.to_numpy(dtype=np.int64)
 starts=np.flatnonzero(np.r_[True,values[1:]!=values[:-1]])
 ends=np.r_[starts[1:],len(frame)]
 row_hash=pd.util.hash_pandas_object(frame[canonical],index=False).to_numpy(dtype=np.uint64)
 growth_hash=pd.util.hash_pandas_object(frame[['key','yoy_pct','pop_pct']],index=False).to_numpy(dtype=np.uint64)
 for start,end in zip(starts,ends):
  series_digests[int(values[start])]=(hashlib.sha256(row_hash[start:end].tobytes()).digest(),hashlib.sha256(growth_hash[start:end].tobytes()).digest())
def aggregate_series_digest(column):
 digest=hashlib.sha256()
 for sid,hashes in sorted(series_digests.items()):
  digest.update(int(sid).to_bytes(8,'little'));digest.update(hashes[column])
 return digest.hexdigest()
started=time.perf_counter();metadata_started=started
series=etl.read_table(folder/'la.series').drop_duplicates('series_id')
mappings={}
for name in manifest['metadata_files']:
 if name=='la.series':continue
 try:mappings[name]=etl.read_table(folder/name)
 except (etl.SourceError,pd.errors.ParserError,ValueError):pass
series_frame=etl.build_series(code,series,etl.decode_series(code,series,mappings))
ids={str(c):i+1 for i,c in enumerate(series_frame.series_code)}
levels={ids[str(r.series_code)] for r in series_frame.itertuples(index=False) if r.unit_kind=='level'}
metadata_sha=digest(series_frame,etl.SERIES_COLUMNS)
del series,mappings
metadata_seconds=time.perf_counter()-metadata_started
metadata_peak=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
bucket_source=ObservationPartitions();bucket_ids=bucket_source.bucket_for_codes(list(ids));sid_bucket=np.zeros(len(ids)+1,dtype=np.int32)
for (c,sid),bucket in zip(ids.items(),bucket_ids):sid_bucket[sid]=bucket
input_rows=0;parse_started=time.perf_counter();buckets=[];stats_parts=[];growth_seconds=0.;fingerprint_seconds=0.;stats_seconds=0.;verification_seconds=0.
if args.version=='before':
 parts=[etl.parse_data_file(folder/name,list(ids)) for name in manifest['data_files']]
 observations=pd.concat(parts,ignore_index=True) if len(parts)>1 else parts[0]
 del parts
 input_rows=len(observations);parse_seconds=time.perf_counter()-parse_started
 parse_peak=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
 phase=time.perf_counter();frame=etl.prepare_observations(observations,ids,levels);del observations;growth_seconds=time.perf_counter()-phase
 phase=time.perf_counter();mask,chunks=etl.changed_chunks(EmptyCursor(),etl.Tables('bls_'),'la',frame);fingerprint_seconds=time.perf_counter()-phase
 phase=time.perf_counter();stats=etl.series_stats(frame);stats_seconds=time.perf_counter()-phase
 processing_peak=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
 canonical_rows=len(frame)
 phase=time.perf_counter();assigned=sid_bucket[frame.series_id.to_numpy(dtype=np.int64)];chunk_assigned=sid_bucket[chunks.series_id.to_numpy(dtype=np.int64)]
 for bucket in range(bucket_source.partitions):
  part=frame.loc[assigned==bucket];subchunks=chunks.loc[chunk_assigned==bucket]
  record_series_digests(part,subchunks)
  buckets.append({'bucket':bucket,'rows':len(part),'row_sha256':digest(part,canonical),'growth_sha256':digest(part,['key','yoy_pct','pop_pct']),'chunks':len(subchunks),'chunk_sha256':digest(subchunks,['key','hash','series_id','year'])})
 stats_sha=digest(stats,stats.columns.tolist());verification_seconds=time.perf_counter()-phase
else:
 for name in manifest['data_files']:
  for batch in etl.iter_data_file(folder/name,list(ids),chunksize=args.chunk_rows):
   input_rows+=len(batch);bucket_source.append(batch)
  del batch
 parse_seconds=time.perf_counter()-parse_started
 parse_peak=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
 canonical_rows=0
 for bucket,raw in bucket_source.iter_partitions(include_empty=True):
  if raw.empty:
   buckets.append({'bucket':bucket,'rows':0,'row_sha256':hashlib.sha256(b'').hexdigest(),'growth_sha256':hashlib.sha256(b'').hexdigest(),'chunks':0,'chunk_sha256':hashlib.sha256(b'').hexdigest()});continue
  phase=time.perf_counter();frame=etl.prepare_observations(raw,ids,levels);del raw;growth_seconds+=time.perf_counter()-phase
  phase=time.perf_counter();mask,chunks=etl.changed_chunks(EmptyCursor(),etl.Tables('bls_'),'la',frame);fingerprint_seconds+=time.perf_counter()-phase
  phase=time.perf_counter();stats_parts.append(etl.series_stats(frame));stats_seconds+=time.perf_counter()-phase
  canonical_rows+=len(frame)
  phase=time.perf_counter();record_series_digests(frame,chunks);buckets.append({'bucket':bucket,'rows':len(frame),'row_sha256':digest(frame,canonical),'growth_sha256':digest(frame,['key','yoy_pct','pop_pct']),'chunks':len(chunks),'chunk_sha256':digest(chunks,['key','hash','series_id','year'])});verification_seconds+=time.perf_counter()-phase
  del frame,mask,chunks
 stats=pd.concat(stats_parts,ignore_index=True).sort_values('series_id').reset_index(drop=True);stats_sha=digest(stats,stats.columns.tolist());processing_peak=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
bucket_source.close()
result={'scope':'all13publishedLAdatafiles+realseries/mappingmetadata;cachereplayonly;allsourceobservations/series;noDB/network/SMTP;IDsassigneddeterministicallyfromrealseriesregister','version':args.version,'source_module_sha256':hashlib.sha256(path.read_bytes()).hexdigest(),'helper_sha256':hashlib.sha256((ROOT/'bounded_observations.py').read_bytes()).hexdigest(),'input_manifest_sha256':hashlib.sha256(args.manifest.read_bytes()).hexdigest(),'input_bytes':sum(r['bytes'] for r in manifest['files'] if r['name'] in manifest['data_files']),'input_rows':input_rows,'canonical_rows':canonical_rows,'partitions':bucket_source.partitions,'series_row_sha256':aggregate_series_digest(0),'series_growth_sha256':aggregate_series_digest(1),'metadata_series':len(series_frame),'observed_series':len(stats),'metadata_sha256':metadata_sha,'stats_sha256':stats_sha,'growth_seconds':growth_seconds,'fingerprint_seconds':fingerprint_seconds,'stats_seconds':stats_seconds,'metadata_seconds':metadata_seconds,'parse_seconds':parse_seconds,'metadata_peak_rss_mib':metadata_peak/(1048576 if sys.platform=='darwin' else 1024),'parse_peak_rss_mib':parse_peak/(1048576 if sys.platform=='darwin' else 1024),'timed_core_stage_seconds':metadata_seconds+parse_seconds+growth_seconds+fingerprint_seconds+stats_seconds,'processing_seconds':time.perf_counter()-started-verification_seconds,'parser_chunk_rows':args.chunk_rows if args.version=='after' else None,'verification_seconds':verification_seconds,'wall_seconds':time.perf_counter()-started,'processing_peak_rss_mib':processing_peak/(1048576 if sys.platform=='darwin' else 1024),'overall_peak_rss_mib':resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/(1048576 if sys.platform=='darwin' else 1024),'python':platform.python_version(),'pandas':pd.__version__,'numpy':np.__version__,'platform':platform.platform(),'buckets':buckets,'limits':['No realdatabaseIDmaporoldfingerprintquery;emptyoldchunksmeansallchunksfingerprinted','ProcessingtimeexcludesdownloadandDBmerge,includeslocalpartitionIO','Beforeprocessingpeakcapturedbeforechecksumverification;afterchecksumsinterleavedwithpartitionsandthereforeincludedinitspeak','MetadataandcanonicalrowdigestsuseSHA256ofpandas64bitrowhashbytesinexactkeyorderperbucket']}
args.output.write_text(json.dumps(result,indent=2)+'\n');print(json.dumps({k:v for k,v in result.items() if k not in ('buckets','limits')}))
