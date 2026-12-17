export interface Project { id:string; name:string }
export interface RunSummary {
  id: string; name: string; status: string; revision: number; completed: number; fixture: boolean; createdAt: string | null;
}
export interface ScreenSummary { id: string; name: string; originalRun: string; latest: RunSummary; runCount: number }
export interface ScreenDetails extends ScreenSummary { runs: RunSummary[] }
export interface PublishedVersion { revision: number; publishedAt: string | null; reviewedAt: string | null; assets: number | null }
export interface Layer { instanceId:string; asset?:string; control?:string; mask?:string; role?:string; fraction?:number; text?:string; key?:string; rule?:string; section:string; box:number[] }
export interface AtlasCell { id:string; label:string; section:string; x:number; y:number; width:number; height:number; center:number[] }
export interface AtlasSheet { id:string; section:string; canvas:number; opaque:boolean; cells:AtlasCell[]; capture?:string|null }
export interface AtlasSingle { id:string; label:string; section:string }
export interface Asset { id:string; label:string; category:string; splitLevel:string; size?:number[]; version?:number; publishedRevision?:number; opaque:boolean; sourceRegion:number[]; sliceInsetsPx?:number[]; provenance?:string; similarity?:number | null; atlasArt?:{size?:number[]; similarity?:number | null; version?:number} }
export interface EventRow { id:number; status:string; message:string; time:string }
export type AssetPhase = 'preparing'|'generating'|'downloading'|'checking'|'reviewing'|'publishing'
export interface Work {
  id:string; name:string; project:string; size:number[]; status:string; completed:number; planned:number; planVersion?:number;
  unknownCalls?:{id:string; kind:string; asset?:string|null; requestId:string|null; maxFen:number; timeout?:boolean}[]; closedAfterUnknown?:boolean; resumable?:number; canRestorePlan?:boolean;
  quotaPause?:{unsent:string[];reviewPending:string[];canResume:boolean};
  screenReview?:{revision:number;status:'pending'|'approved'};
  screenId?:string; mode?:'quick'|'professional'; progressivePublish?:boolean;
  analysisIssue?:{code:string;field?:string;message:string};
  analysisWarnings?:{code:'drawing_rule'|'unplaced_asset'|'unclear_layer'|'unclear_asset'|'mixed_layer';instanceId:string;assetId?:string|null;layer:number;message:string;reviewLayers?:string[];excludeByDefault?:boolean}[];
  analysisPhase?:'requesting'|'receiving'|'validating'; assetPhases?:Record<string,AssetPhase>; assetPhaseStarted?:Record<string,string>;
  scope:string; reserved:number; estimated:number|null; revision:number; fixture:boolean; cancel:boolean;
  reviewCandidates?:Record<string,{id:string; similarity:number | null; atlas?:boolean}>;
  plan:{assets:Asset[];layers:Layer[]}|null; atlases?:AtlasSheet[]; atlasSingles?:AtlasSingle[]; assets:Record<string,Asset>; failures:Record<string,string>; events:EventRow[]
}
export interface Health { scope:string; provider:string|null; fixture:boolean; analysisMaxFen:number|null }
export const states:Record<string,string> = {
  unavailable:'生成服务未配置', analyzing:'分析中', awaiting_confirmation:'待确认', producing:'生产中',
  reviewing:'复核中', regenerating:'单件重做', partial:'部分完成', completed:'计划交付可用',
  uncertain:'结果待核实', quota_paused:'额度暂停', failed:'任务未完成', interrupted:'生产已中断', cancelled:'已取消',
}
export function generatedAsset(asset:{provenance?:string}){
  return asset.provenance==='independent'||asset.provenance==='fixture'||asset.provenance==='atlas'
}
export function yuan(n:number|null) { return n===null ? '待估算' : '¥'+(n/100).toFixed(2) }
export async function apiResponse(path:string, body?:unknown):Promise<Response> {
  const options:RequestInit = body===undefined ? {} : {
    method:'POST', body:body instanceof FormData ? body : JSON.stringify(body),
    headers:body instanceof FormData ? {} : {'Content-Type':'application/json'},
  }
  const response = await fetch('/api'+path, options)
  if (!response.ok) {
    if(response.status===401 && !path.startsWith('/auth/')) window.dispatchEvent(new Event('gameui-sign-in'))
    const result = await response.json().catch(()=>null)
    const detail = result?.detail
    throw new Error(typeof detail==='string' ? detail : Array.isArray(detail) ? '输入不符合要求，请检查表单。' : '连接服务失败，请重试。')
  }
  return response
}
export async function api<T>(path:string, body?:unknown):Promise<T> {
  return (await apiResponse(path,body)).json()
}
