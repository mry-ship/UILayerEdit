<script setup lang="ts">
import { computed,nextTick,onBeforeUnmount,onMounted,ref } from 'vue'
import { useRoute } from 'vue-router'
import PlanEditor from './PlanEditor.vue'
import SimilarityBadge from '../components/SimilarityBadge.vue'
import { Layers, Download, Folder, ChevronRight, ChevronDown, Eye, EyeOff, ImageIcon, Search, Sparkles, Upload, FileText, Info, Check, Minus, Plus, Maximize, PanelLeftClose, PanelBottomClose, X } from 'lucide-vue-next'
import { api,generatedAsset,states,yuan,type Project,type Asset,type Work,type Layer,type AssetPhase,type AtlasCell,type AtlasSheet,type AtlasSingle } from '../services'
const id=String(useRoute().params.id)
const base='/runs/'+id
const url='/api'+base
const task=ref<Work>(), project=ref<Project>(), error=ref(''), disconnected=ref(false), pending=ref(false)
const tab=ref<'source'|'results'|'paired'>('source')
const resultView=ref<'assets'|'preview'|'transparent'|'compare'|'atlas'|'placed'>('assets')
const annotations=ref(true), revealing=ref(false)
const listMode=ref('instances'), selected=ref(''), search=ref(''), category=ref('')
const hidden=ref(new Set<string>()), closed=ref(new Set<string>())
const left=ref(true),details=ref(true),zoom=ref(100),canvas=ref<HTMLElement>(), galleryItems=ref<HTMLElement>()
const dialog=ref<'regenerate'|'export'|''>(''),notes=ref(''), format=ref('unity'), replaceFile=ref<HTMLInputElement>()
const atlasView=ref<AtlasSheet|null>(null)
const atlasPick=ref(false)
const excluded=ref<string[]>([]), excludedLayers=ref<string[]>([]), now=ref(Date.now())
let stream:EventSource|undefined, timer:ReturnType<typeof setInterval>|undefined
let revealTimer:ReturnType<typeof setTimeout>|undefined
let refreshing:Promise<void>|undefined, refreshRequested=false, disposed=false
const assets=computed(()=>Object.values(task.value?.assets??{}))
const candidates=computed(()=>Object.entries(task.value?.reviewCandidates??{}).flatMap(([id,review])=>{
  const asset=plannedById.value.get(id)
  return asset?[{asset,review}]:[]
}))
const categories=computed(()=>[...new Set([...assets.value,...candidates.value.map(row=>row.asset)].map(a=>a.category))])
const labels:Record<string,string>={Background:'背景',Panel:'面板',Button:'按钮',UI_Icon:'功能图标',Item:'道具图标',Skill:'技能',Portrait:'人物',Avatar_Frame:'头像框',Slot:'槽位',Card:'卡牌',Bar:'状态条',HUD:'HUD',Tab:'标签',Popup:'弹窗',Decoration:'装饰',Effect:'特效'}
function matchesAsset(a:Asset, atlas=false){
  const name=markedName(a.label, atlas||a.provenance==='atlas')
  return (name.includes(search.value)||a.label.includes(search.value)||a.id.includes(search.value))&&(!category.value||a.category===category.value)
}
function markedName(label:string, atlas?:boolean){
  return atlas?`图集·${label}`:label
}
const filteredCandidates=computed(()=>candidates.value.filter(row=>matchesAsset(row.asset,!!row.review.atlas)))
const atlasResults=computed(()=>assets.value.filter(asset=>(!!asset.atlasArt||asset.provenance==='atlas')&&matchesAsset(asset,true)))
const soloResults=computed(()=>assets.value.filter(asset=>asset.provenance!=='atlas'&&matchesAsset(asset)))
const atlasCandidateResults=computed(()=>filteredCandidates.value.filter(row=>row.review.atlas))
const soloCandidateResults=computed(()=>filteredCandidates.value.filter(row=>!row.review.atlas))
const instances=computed(()=>task.value?.plan?.layers??[])
const plannedById=computed(()=>new Map(task.value?.plan?.assets.map(asset=>[asset.id,asset])))
const sourceLayers=computed(()=>instances.value.filter(layer=>
  !hidden.value.has(layer.instanceId) && (layer.asset || layer.instanceId===selected.value)
))
const previewBatchSize=8
const previewRevision=computed(()=>{
  const work=task.value
  if(!work)return 0
  if(work.progressivePublish&&work.status==='producing'&&!work.cancel){
    return work.revision?Math.max(1,Math.floor(work.revision/previewBatchSize)*previewBatchSize):0
  }
  return work.revision
})
const previewLayers=computed(()=>instances.value.filter(layer=>{
  const asset=layer.asset?task.value?.assets[layer.asset]:undefined
  return !hidden.value.has(layer.instanceId)&&(!layer.asset||!!asset&&(asset.publishedRevision??0)<=previewRevision.value)
}))
const atlases=computed(()=>task.value?.atlases??[])
const atlasSingles=computed(()=>task.value?.atlasSingles??[])
const busy=computed(()=>['analyzing','producing','reviewing','regenerating'].includes(task.value?.status??''))
const sections=computed(()=>{
  const map=new Map<string,Layer[]>()
  for(const layer of instances.value){const values=map.get(layer.section)??[];values.push(layer);map.set(layer.section,values)}
  return [...map]
})
const currentLayer=computed(()=>instances.value.find(row=>row.instanceId===selected.value))
const key=computed(()=>currentLayer.value?.asset??selected.value)
const current=computed(()=>task.value?.assets[key.value])
const currentCandidate=computed(()=>task.value?.reviewCandidates?.[key.value])
const viewingAtlas=computed(()=>atlasPick.value&&!!current.value?.atlasArt)
const redoingAtlas=computed(()=>atlasPick.value&&(viewingAtlas.value||current.value?.provenance==='atlas'||!!currentCandidate.value?.atlas))
const redoHint=computed(()=>{
  if(redoingAtlas.value&&current.value&&current.value.provenance!=='atlas') return '开始重做只更换这张图集拆分，单独生成的版本保持不动。'
  if(redoingAtlas.value) return '开始重做这张图集拆分。'
  return '候选通过审核后切换。'
})
const assetSource=computed(()=>{
  if(!current.value&&!currentCandidate.value) return '待生成'
  if(current.value?.provenance==='fixture') return '测试素材'
  if(current.value?.provenance==='uploaded') return '用户上传'
  if(redoingAtlas.value||current.value?.provenance==='atlas') return '图集混合拆分'
  return '独立生成'
})
const plannedAsset=computed(()=>plannedById.value.get(key.value))
const related=computed(()=>instances.value.filter(l=>l.asset===key.value).length)
const art=computed(()=>current.value??plannedAsset.value)
const review=computed(()=>task.value?.status==='awaiting_confirmation')
const planWarnings=computed(()=>review.value?(task.value?.analysisWarnings??[]):[])
function excludeWarningAsset(warning:NonNullable<Work['analysisWarnings']>[number]){
  return warning.excludeByDefault||warning.code==='unplaced_asset'||warning.code==='unclear_layer'
}
const warningLayers=computed(()=>new Set(planWarnings.value.flatMap(warning=>[warning.instanceId,...(warning.reviewLayers??[])])))
const analysisActive=computed(()=>task.value?.status==='analyzing'&&!task.value.cancel&&!!task.value.analysisPhase)
const analysisLabels={requesting:'等待模型输出',receiving:'正在接收模型正文',validating:'正在校验资产计划'}
const analysisStatus=computed(()=>{
  const work=task.value
  if(work?.status!=='analyzing')return ''
  if(work.cancel)return '正在停止分析'
  return work.analysisPhase?analysisLabels[work.analysisPhase]:'排队中，等待开始分析'
})
const analysisFailure=computed(()=>task.value?.status==='failed'&&!task.value.plan)
const analysisUncertain=computed(()=>task.value?.status==='uncertain'&&!task.value.plan&&
  task.value.unknownCalls?.some(call=>call.kind==='analysis'))
const retryAnalysis=computed(()=>({
  path:'/decompose/new',
  query:{project:task.value?.project,screen:task.value?.screenId??id,source:id},
}))
const isProducing=computed(()=>task.value?.status==='producing'||task.value?.status==='regenerating')
const runningLabels:Record<AssetPhase,string>={
  preparing:'准备参考图',generating:'等待模型生成',downloading:'下载素材',
  checking:'检查 PNG',reviewing:'视觉审核',publishing:'发布中',
}
const phaseOrder=Object.keys(runningLabels) as AssetPhase[]
const analysisProgressLabel='截图分析正在进行'
const unknownAssets=computed(()=>new Set(task.value?.unknownCalls?.flatMap(row=>row.asset?[row.asset]:[])??[]))
const quotaUnsent=computed(()=>new Set(task.value?.quotaPause?.unsent??[]))
const quotaReview=computed(()=>new Set(task.value?.quotaPause?.reviewPending??[]))
const trackedAssets=computed(()=>task.value?.plan?.assets??[])
const handled=computed(()=>trackedAssets.value.filter(a=>task.value?.assets[a.id]||task.value?.failures[a.id]).length)
const missingCount=computed(()=>trackedAssets.value.filter(a=>task.value?.failures[a.id]&&!task.value.assets[a.id]&&!unknownAssets.value.has(a.id)).length)
const keptAfterFailure=computed(()=>trackedAssets.value.filter(a=>task.value?.failures[a.id]&&task.value.assets[a.id]&&!unknownAssets.value.has(a.id)).length)
const missingUnknown=computed(()=>trackedAssets.value.filter(a=>unknownAssets.value.has(a.id)&&!task.value?.assets[a.id]).length)
const activeAssets=computed(()=>{
  const work=task.value
  if(!work||(!isProducing.value&&!['uncertain','quota_paused'].includes(work.status)))return []
  return trackedAssets.value.flatMap(a=>{
    const phase=work.assetPhases?.[a.id]
    if(!phase||(work.failures[a.id]&&work.status!=='regenerating'))return []
    const started=work.assetPhaseStarted?.[a.id]
    return [{id:a.id,label:a.label,phase,seconds:started?Math.max(0,Math.floor((now.value-Date.parse(started))/1000)):null}]
  })
})
function assetStage(id:string){
  const work=task.value
  if(!work||!id)return ''
  const phase=work.assetPhases?.[id]
  if((isProducing.value||work.status==='quota_paused')&&phase&&(!work.failures[id]||work.status==='regenerating'))return runningLabels[phase]
  if(unknownAssets.value.has(id))return '待核实'
  if(quotaReview.value.has(id))return '额度暂停 · 待审核'
  if(quotaUnsent.value.has(id))return '额度暂停 · 未提交'
  if(work.assets[id])return work.failures[id]?'保留上版':'已发布'
  if(work.failures[id])return '未通过'
  if(work.status==='awaiting_confirmation')return '待确认'
  if(work.status==='producing'&&!work.cancel)return '待生产'
  return ''
}
const sourceMarkers=computed(()=>{
  const gap=Math.min(65,680/Math.max(1,sourceLayers.value.length-1))
  return sourceLayers.value.map((layer,index)=>{
    const stage=layer.asset?assetStage(layer.asset):''
    const state=warningLayers.value.has(layer.instanceId)?'attention':
      stage==='已发布'||stage==='保留上版'?'published':
      stage==='未通过'||stage==='待核实'||stage.startsWith('额度暂停')?'attention':
      stage&&phaseOrder.some(phase=>runningLabels[phase]===stage)?'working':'recognized'
    const [width,height]=task.value?.size??[1,1]
    const backdrop=plannedById.value.get(layer.asset??'')?.category==='Background' ||
      layer.box[2]!*layer.box[3]!>=width*height*.8
    const label=layerLabel(layer)
    return {id:layer.instanceId,asset:layer.asset,state,backdrop,
      label:stage?label+' · '+stage:label,
      style:{...location(layer),'--reveal-delay':Math.round(index*gap)+'ms'}}
  })
})
const paired=computed(()=>tab.value==='paired')
const annotatedSource=computed(()=>tab.value==='source'||paired.value)
const galleryOpen=computed(()=>paired.value||(tab.value==='results'&&resultView.value==='assets'))
const compareOpen=computed(()=>tab.value==='results'&&resultView.value==='compare')
const atlasCompareOpen=computed(()=>tab.value==='results'&&resultView.value==='atlas')
const placedCompareOpen=computed(()=>tab.value==='results'&&resultView.value==='placed')
const showZoom=computed(()=>annotatedSource.value||compareOpen.value||atlasCompareOpen.value||placedCompareOpen.value||resultView.value==='preview')
const stageViews=computed(()=>compareOpen.value?['source','preview'] as const:
  annotatedSource.value?['source'] as const:['preview'] as const)
const selectedCost=computed(()=>{
  const plan=task.value
  if(!plan || plan.estimated===null || !plan.planned)return null
  return plan.estimated / plan.planned * (plan.planned-excluded.value.length)
})
const canCancel=computed(()=>!!task.value&&!task.value.cancel&&['analyzing','producing','reviewing','regenerating','awaiting_confirmation'].includes(task.value.status))
const atlasRetry=computed(()=>task.value?.status==='uncertain'&&!!task.value.plan&&(task.value.unknownCalls??[]).some(call=>call.kind==='generation'))
const canRegenerate=computed(()=>!!plannedAsset.value&&!unknownAssets.value.has(key.value)&&['completed','partial','failed','uncertain'].includes(task.value?.status??''))
const canReplace=computed(()=>['completed','partial','failed','uncertain','cancelled'].includes(task.value?.status??'')||
  (task.value?.status==='quota_paused'&&task.value.quotaPause?.canResume===true))
const ratio=computed(()=>task.value?task.value.size[0]/(task.value.size[1]||1):16/9)
const preview=computed(()=>{
  const base=url+'/preview?revision='+previewRevision.value
  if(!hidden.value.size)return base
  const digits=new Uint8Array(Math.ceil(instances.value.length/4))
  instances.value.forEach((layer,i)=>{if(hidden.value.has(layer.instanceId))digits[i>>2]! |= 1 << (i%4)})
  return base+'&mask='+Array.from(digits,n=>n.toString(16)).join('')
})
const approved=computed(()=>task.value?.screenReview?.status==='approved' &&
  task.value.screenReview.revision===task.value.revision && task.value.status==='completed')
async function confirmScreen(){
  const revision=task.value?.revision
  const images=Array.from(canvas.value?.querySelectorAll<HTMLImageElement>('.stage-image img')??[])
  if(!revision || !compareOpen.value || images.length!==2 || hidden.value.size)return
  try{await Promise.all(images.map(img=>img.decode()))}
  catch{error.value='请等两张预览图加载成功后再确认。';return}
  await action('/screen-review',{revision})
}
function sprite(id:string){return url+'/assets/'+id+'.png?asset_version='+task.value?.assets[id]?.version}
function atlasSprite(asset:Asset){return url+'/assets/'+asset.id+'.png?source=atlas&asset_version='+(asset.atlasArt?.version??asset.version)}
function candidateSprite(id:string,reviewId:string){return url+'/assets/'+id+'.png?candidate='+reviewId}
function layerLabel(layer:Layer){return plannedById.value.get(layer.asset??'')?.label??layer.text??layer.rule??layer.instanceId}
function atlasInstance(sheet:AtlasSheet,cell:AtlasCell){
  return instances.value.find(layer=>layer.asset===cell.id&&layer.section===(cell.section||sheet.section))
    ??instances.value.find(layer=>layer.asset===cell.id)
}
function singleInstance(item:AtlasSingle){
  return instances.value.find(layer=>layer.asset===item.id&&layer.section===item.section)
    ??instances.value.find(layer=>layer.asset===item.id)
}
function atlasTitle(sheet:AtlasSheet,index:number){return '图集'+(index+1)+' '+sheet.canvas+'×'+sheet.canvas}
function atlasResult(sheet:AtlasSheet){
  return url+'/atlases/'+sheet.id+'/result?v='+(sheet.capture||'')
}
function atlasReady(sheet:AtlasSheet){
  return !!sheet.capture
}
const atlasPlacedReady=computed(()=>atlases.value.some(atlasReady))
const atlasPlacedUrl=computed(()=>{
  const versions=atlases.value.flatMap(sheet=>sheet.cells.map(cell=>{
    const asset=task.value?.assets[cell.id]
    return (asset?.version??0)+'-'+(asset?.atlasArt?.version??0)
  }))
  return url+'/atlas-screen?v='+versions.join('.')
})
function reviewLayerLabel(id:string){
  const layer=instances.value.find(row=>row.instanceId===id)
  return layer?layerLabel(layer):id
}
function showComparison(){
  tab.value='results'
  resultView.value='compare'
  hidden.value=new Set()
}
function selectAsset(selection:string, atlas=false){
  atlasPick.value=atlas
  selected.value=selection
  details.value=true
}
async function selectMarker(layerId:string){
  selectAsset(layerId)
  if(!paired.value)return
  await nextTick()
  const grid=galleryItems.value
  const card=grid?.querySelector('button[aria-pressed="true"]')
  if(!grid||!card)return
  const bounds=grid.getBoundingClientRect()
  const tile=card.getBoundingClientRect()
  if(tile.top<bounds.top)grid.scrollTop+=tile.top-bounds.top
  else if(tile.bottom>bounds.bottom)grid.scrollTop+=tile.bottom-bounds.bottom
}
async function locateWarning(layerId:string){
  if(!paired.value)tab.value='source'
  annotations.value=true
  if(hidden.value.has(layerId))hidden.value=changeSet(hidden.value,layerId)
  selectAsset(layerId)
  await nextTick()
  canvas.value?.scrollIntoView({block:'nearest'})
}
function changeSet(source:Set<string>,key:string){const next=new Set(source);if(next.has(key))next.delete(key);else next.add(key);return next}
function location(l:Layer){const [w,h]=task.value?.size??[1,1];return {left:l.box[0]!/w*100+'%',top:l.box[1]!/h*100+'%',width:l.box[2]!/w*100+'%',height:l.box[3]!/h*100+'%'}}
function applyTask(work:Work){
  if(task.value && task.value.events.length>work.events.length)return
  const planArrived=!!task.value && !task.value.plan && !!work.plan
  if(work.status==='awaiting_confirmation'&&(!task.value||planArrived)){
    excluded.value=[...new Set(work.analysisWarnings?.flatMap(warning=>
      excludeWarningAsset(warning)&&warning.assetId?[warning.assetId]:[])??[])]
    excludedLayers.value=[]
  }
  task.value=work
  if(planArrived && annotatedSource.value && annotations.value){
    revealing.value=true
    revealTimer=setTimeout(()=>{revealing.value=false},920)
  }
  if(work.plan){
    const ids=new Set(work.plan.assets.map(a=>a.id))
    excluded.value=excluded.value.filter(id=>ids.has(id))
    const selectionExists=ids.has(selected.value)||work.plan.layers.some(layer=>layer.instanceId===selected.value)
    if(!selectionExists) selected.value=Object.keys(work.assets)[0]??work.plan.assets[0]?.id??''
  }
}
function refresh(){
 if(disposed)return Promise.resolve()
 if(refreshing){
   refreshRequested=true
   return refreshing
 }
 refreshing=(async()=>{
   do{
     refreshRequested=false
     try{
       const work=await api<Work>(base)
       if(disposed)return
       applyTask(work)
     }catch(e){if(!disposed)error.value=(e as Error).message}
   }while(refreshRequested&&!disposed)
 })().finally(()=>{refreshing=undefined})
 return refreshing
}
onMounted(async()=>{
 await refresh()
 if(disposed)return
 const after=task.value?.events.at(-1)?.id??0
 stream=new EventSource(url+'/events?after='+after)
 stream.addEventListener('access-ended',()=>{stream?.close();void refresh()})
 stream.onopen=()=>{disconnected.value=false}
 stream.onmessage=event=>{
   const cursor=task.value?.events.at(-1)?.id??0
   if(!event.lastEventId||Number(event.lastEventId)>cursor)void refresh()
 }
 stream.onerror=()=>{disconnected.value=true}
 timer=setInterval(()=>{
   now.value=Date.now()
   if(disconnected.value)void refresh()
 },1000)
 if(task.value)try{project.value=await api<Project>('/projects/'+task.value.project)}catch{}
})
onBeforeUnmount(()=>{
  disposed=true
  stream?.close()
  if(timer)clearInterval(timer)
  if(revealTimer)clearTimeout(revealTimer)
})
async function action(path:string,body:unknown){
  pending.value=true;error.value=''
  try{await api(base+path,body);await refresh();return true}
  catch(e){error.value=(e as Error).message;return false}
  finally{pending.value=false}
}
async function regenerate(){if(await action('/assets/'+key.value+'/regenerate',{notes:notes.value,atlas:redoingAtlas.value})){dialog.value='';notes.value=''}}
async function replace(event:Event){
 const input=event.target as HTMLInputElement, file=input.files?.[0];input.value=''
 if(!file)return
 if(file.type!=='image/png'){error.value='替换素材需要 PNG。';return}
 const form=new FormData();form.append('image',file)
 await action('/assets/'+key.value+'/replace',form)
}
function time(value:string){return new Date(value).toLocaleTimeString('zh-CN',{hour12:false})}
async function fullscreen(){try{if(document.fullscreenElement)await document.exitFullscreen();else await canvas.value?.requestFullscreen()}catch{error.value='无法进入全屏。'}}
</script>

<template>
<div class="workspace" @keydown.escape="dialog='';atlasView=null">
 <header class="work-header"><RouterLink class="brand" to="/studio"><span class="brand-g">G</span>Game UI Studio</RouterLink>
  <div v-if="task" class="crumb"><RouterLink :to="'/projects/'+task.project">{{project?.name??'项目'}}</RouterLink><span>/</span>{{task.name}}</div>
  <div class="work-actions"><span v-if="task" class="saved"><Check :size="16"/>原图已保存</span><button :disabled="!task?.revision" class="primary" @click="dialog='export'"><Download :size="19"/>导出资源包</button></div>
 </header>
 <p v-if="error" class="work-alert" role="alert">{{error}} <button class="plain" @click="refresh">重试</button></p>
 <p v-if="task?.fixture" class="work-alert" role="status"><Info :size="16"/>自动化测试任务 · 输出为测试素材</p>
 <p v-if="disconnected" class="work-alert" role="status">实时连接已断开，正在从服务端恢复状态。</p>
 <div v-if="task" class="work-grid" :class="{'no-left':!left}">
   <aside v-if="left" class="work-left">
    <section class="work-panel layer-panel">
     <div class="work-tabs"><button :class="{active:listMode==='instances'}" @click="listMode='instances'">图层实例</button><button :class="{active:listMode==='atlases'}" @click="listMode='atlases'">图集混合</button><button :class="{active:listMode==='assets'}" @click="listMode='assets'">唯一资产</button></div>
     <div class="tree-list" v-if="listMode==='atlases'">
      <button class="atlas-mix" :disabled="pending||busy||(!atlases.length&&!atlasSingles.length)" @click="action('/atlases/generate',{})">{{atlasRetry?'重试':'按图集混合生成'}}</button>
      <p v-if="!atlases.length&&!atlasSingles.length" class="dim">暂无可生成的图。</p>
      <div v-for="(sheet,index) in atlases" :key="sheet.id">
       <div class="tree-row atlas-root">
        <button class="tree-group" @click="closed=changeSet(closed,sheet.id)"><ChevronRight v-if="closed.has(sheet.id)" :size="15"/><ChevronDown v-else :size="15"/><Folder :size="17"/>{{atlasTitle(sheet,index)}}</button>
        <button class="atlas-look" @click="atlasView=sheet">预览</button>
        <button class="atlas-go" :disabled="pending||busy" @click="action('/atlases/'+sheet.id+'/generate',{})">生成</button>
       </div>
       <div v-if="!closed.has(sheet.id)" v-for="cell in sheet.cells" :key="cell.id" class="tree-row" :class="{chosen:selected===(atlasInstance(sheet,cell)?.instanceId)||selected===cell.id}">
        <button class="tree-name" :title="cell.width+'×'+cell.height+' · 中心 '+cell.center.join(',')" @click="selectAsset(atlasInstance(sheet,cell)?.instanceId??cell.id)"><ImageIcon :size="16"/>{{cell.label}}</button>
        <button v-if="atlasInstance(sheet,cell)" class="icon-btn" :aria-label="(hidden.has(atlasInstance(sheet,cell)!.instanceId)?'显示':'隐藏')+cell.label" @click="hidden=changeSet(hidden,atlasInstance(sheet,cell)!.instanceId)"><EyeOff v-if="hidden.has(atlasInstance(sheet,cell)!.instanceId)" :size="17"/><Eye v-else :size="17"/></button>
       </div>
      </div>
      <div v-if="atlasSingles.length">
       <button class="tree-group" @click="closed=changeSet(closed,'atlas-singles')"><ChevronRight v-if="closed.has('atlas-singles')" :size="15"/><ChevronDown v-else :size="15"/><Folder :size="17"/>单图模式</button>
       <div v-if="!closed.has('atlas-singles')" v-for="item in atlasSingles" :key="item.id" class="tree-row" :class="{chosen:selected===(singleInstance(item)?.instanceId)||selected===item.id}">
        <button class="tree-name" @click="selectAsset(singleInstance(item)?.instanceId??item.id)"><ImageIcon :size="16"/>{{item.label}}</button>
        <button v-if="singleInstance(item)" class="icon-btn" :aria-label="(hidden.has(singleInstance(item)!.instanceId)?'显示':'隐藏')+item.label" @click="hidden=changeSet(hidden,singleInstance(item)!.instanceId)"><EyeOff v-if="hidden.has(singleInstance(item)!.instanceId)" :size="17"/><Eye v-else :size="17"/></button>
       </div>
      </div>
     </div>
     <div class="tree-list" v-else-if="listMode==='instances'">
      <p v-if="!sections.length" class="dim">暂无图层计划</p>
      <div v-for="[name,layers] in sections" :key="name">
       <button class="tree-group" @click="closed=changeSet(closed,name)"><ChevronRight v-if="closed.has(name)" :size="15"/><ChevronDown v-else :size="15"/><Folder :size="17"/>{{name}}</button>
       <div v-if="!closed.has(name)" v-for="layer in layers" :key="layer.instanceId" class="tree-row" :class="{chosen:selected===layer.instanceId||(selected===layer.asset)}">
        <button class="tree-name" @click="selectAsset(layer.instanceId)"><ImageIcon :size="16"/>{{layerLabel(layer)}}</button>
        <button class="icon-btn" :aria-label="(hidden.has(layer.instanceId)?'显示':'隐藏')+layerLabel(layer)" @click="hidden=changeSet(hidden,layer.instanceId)"><EyeOff v-if="hidden.has(layer.instanceId)" :size="17"/><Eye v-else :size="17"/></button>
       </div>
      </div>
     </div>
     <div class="tree-list" v-else><p v-if="!task.plan" class="dim">暂无资产计划</p>
      <div v-for="a in task.plan?.assets" :key="a.id" class="tree-row" :class="{chosen:key===a.id}">
       <button class="tree-name" @click="selectAsset(a.id)"><ImageIcon :size="16"/>{{a.label}}</button>
       <span v-if="assetStage(a.id)" class="asset-stage">{{assetStage(a.id)}}</span>
      </div>
     </div>
    </section>
    <section class="work-panel progress-panel">
      <div class="work-head"><h2><Layers :size="18"/>任务生产进度</h2><strong>{{task.planned?handled+' / '+task.planned:'—'}}</strong></div>
      <div v-if="analysisActive" class="analysis-meter" role="progressbar"  :aria-label="analysisProgressLabel"><span></span></div>
      <template v-if="task.planned && task.status!=='awaiting_confirmation'">
        <div class="progress-line"><progress :value="handled" :max="task.planned" aria-label="资产处理进度"/><span>{{Math.round(handled/task.planned*100)}}%</span></div>
        <p class="production-totals">已处理 {{handled}} · 已发布 {{task.completed}}<span v-if="missingCount"> · 未通过 {{missingCount}}</span><span v-if="missingUnknown"> · 待核实 {{missingUnknown}}</span><span v-if="keptAfterFailure"> · 重做未过，保留上版 {{keptAfterFailure}}</span><span v-if="task.quotaPause"> · 额度暂停 {{quotaUnsent.size+quotaReview.size}}</span></p>
        <div v-for="item in activeAssets" :key="item.id" class="asset-run-step">
          <strong>{{item.label}}</strong>
          <div class="asset-run-caption"><span>{{runningLabels[item.phase]}}</span><span v-if="item.seconds!==null">{{item.seconds}} 秒</span></div>
          <div class="asset-run-track" aria-hidden="true">
            <span v-for="(step,index) in phaseOrder" :key="step" :class="{done:index<phaseOrder.indexOf(item.phase),active:step===item.phase}"></span>
          </div>
        </div>
      </template>
      <p role="status" class="status-text">{{analysisStatus || states[task.status] || task.status}}</p>
      <div v-if="analysisFailure" class="call-notice analysis-recovery">
        <p>{{task.analysisIssue?.message??'这次分析未生成可用的资产计划。原图已保留。'}}</p>
        <RouterLink :to="retryAnalysis">使用原图重新分析</RouterLink>
      </div>
      <section v-if="task.quotaPause" class="call-notice">
        <p><span v-if="quotaUnsent.size">{{quotaUnsent.size}} 项未提交</span><span v-if="quotaUnsent.size&&quotaReview.size"> · </span><span v-if="quotaReview.size">{{quotaReview.size}} 项已有候选图，等待审核</span></p>
        <p v-if="!task.quotaPause.canResume">正在等待已开始的调用完成。</p>
        <button v-else class="primary" :disabled="pending" @click="action('/resume',{})">额度恢复后继续</button>
        <RouterLink to="/account">查看费用与调用记录</RouterLink>
      </section>
      <div v-if="task.status==='cancelled'&&!task.quotaPause" class="call-notice cancel-recovery">
        <p v-if="task.canRestorePlan">原资产计划已保留，重新发起后可确认生产。</p>
        <p v-else-if="task.resumable">可继续生产 {{task.resumable}} 项未发送资产。</p>
        <p v-else>可沿用原图创建新任务。</p>
        <button v-if="task.canRestorePlan||task.resumable" class="primary" :disabled="pending" @click="action('/resume',{})">重新发起</button>
        <RouterLink v-else class="primary" :to="retryAnalysis">{{task.plan?'重新发起':'使用原图重新分析'}}</RouterLink>
      </div>
      <section v-if="task.unknownCalls?.length" class="call-notice">
        <p v-if="analysisUncertain">本次截图分析未取得可用的资产计划。结束本地任务后，可使用原图重新分析。请用供应商请求号核对本次账单。</p>
        <p v-else-if="atlasRetry">{{(task.unknownCalls??[]).some(call=>call.timeout)?'图集请求超过 180 秒没有返回。':'图集请求没有返回。'}}上次调用仍可能计费，确认后可以重试。</p>
        <p v-else>这些调用的结果待核实。请用调用编号核对网关记录与账单。</p>
        <button v-if="atlasRetry" class="primary" :disabled="pending" @click="action('/atlases/generate',{})">重试</button>
        <button v-if="task.status==='uncertain'&&task.resumable&&!task.quotaPause" class="primary" :disabled="pending" @click="action('/resume',{})">继续 {{task.resumable}} 项未发送资产</button>
        <div v-for="call in task.unknownCalls" :key="call.id">
          <p v-if="call.asset">{{trackedAssets.find(asset=>asset.id===call.asset)?.label??call.asset}}</p>
          <strong>{{(call.kind==='generation'&&!call.asset?'图集生图':({analysis:'截图分析',generation:'单件生图',review:'单件视觉复核'} as Record<string,string>)[call.kind])??call.kind}}</strong>
          · 单次预留上限 {{yuan(call.maxFen)}}<br>本地调用编号 <code>{{call.id}}</code>
          <template v-if="call.requestId"><br>供应商请求号 <code>{{call.requestId}}</code></template>
        </div>
        <RouterLink v-if="task.scope==='screen'" to="/account">查看费用与调用记录</RouterLink>
        <template v-if="task.status==='uncertain'">
          <p>结束本地任务会保留原图、已有资产及待核实的费用记录。</p>
          <button class="dark-btn" :disabled="pending" @click="action('/cancel',{})">结束本地任务</button>
        </template>
      </section>
      <button v-if="canCancel" :disabled="pending" class="dark-btn" @click="action('/cancel',{})">停止新请求</button>
    </section>
    <section class="work-panel activity"><div class="work-head"><h2><FileText :size="17"/>Agent 任务记录</h2></div>
     <ol aria-live="polite" aria-relevant="additions"><li v-for="e in [...task.events].reverse()" :key="e.id"><time>{{time(e.time)}}</time><span>{{e.message}}</span></li></ol>
    </section>
   </aside>
   <main class="work-middle">
    <section ref="canvas" class="work-panel canvas-panel">
      <div class="canvas-head">
        <div class="work-tabs canvas-tabs" aria-label="工作台视图">
          <button type="button" :aria-pressed="tab==='source'" :class="{active:tab==='source'}" @click="tab='source'">原图</button>
          <button type="button" :aria-pressed="tab==='results'" :class="{active:tab==='results'}" @click="tab='results';resultView='assets'">拆分结果</button>
          <button type="button" :aria-pressed="paired" :class="{active:paired}" @click="tab='paired';annotations=true">同框对比</button>
        </div>
        <div class="panel-toggles">
          <label v-if="tab==='results'" class="result-view">
            <span>结果视图</span>
            <select v-model="resultView" aria-label="结果视图">
              <option value="assets">独立美术资源</option>
              <option value="preview" :disabled="!task.revision">重组预览</option>
              <option value="transparent" :disabled="!assets.length">透明图层</option>
              <option value="compare" :disabled="!task.revision">并排对比</option>
              <option value="atlas" :disabled="!(task.atlases||[]).length">图集并排对比</option>
              <option value="placed" :disabled="!(task.atlases||[]).length">图集拼回对比</option>
            </select>
          </label>
          <button class="icon-btn" :title="left?'折叠图层树':'展开图层树'" aria-label="折叠或展开图层树" :aria-expanded="left" @click="left=!left"><PanelLeftClose :size="17"/></button>
          <button class="icon-btn" :title="details?'折叠资产详情':'展开资产详情'" aria-label="折叠或展开资产详情" :aria-expanded="details" @click="details=!details"><PanelBottomClose :size="17"/></button>
          <button class="icon-btn" title="全屏" aria-label="全屏" @click="fullscreen"><Maximize :size="17"/></button>
        </div>
      </div>
      <div class="workspace-view" :class="{'paired-view':paired}">
        <section v-if="annotatedSource||!galleryOpen" class="workspace-source" :aria-label="paired?'原图标注':undefined">
          <div v-if="paired" class="work-head"><h2><ImageIcon :size="19"/>原图标注</h2></div>
          <div class="canvas-content" :class="{compare:compareOpen||placedCompareOpen}">
            <div v-if="!annotatedSource&&resultView==='transparent'" class="transparent-stage checker similarity-preview">
              <img v-if="current" :src="sprite(current.id)" :alt="current.label+' · 透明图层'">
              <span v-else>选择已交付资产查看透明图层</span>
              <SimilarityBadge v-if="current&&generatedAsset(current)" :score="current.similarity"/>
            </div>
            <div v-else-if="atlasCompareOpen" class="atlas-compare">
              <section v-for="(sheet,index) in task.atlases" :key="sheet.id" class="atlas-pair">
                <h3>{{atlasTitle(sheet,index)}} · {{sheet.cells.length}} 张</h3>
                <div class="atlas-pair-row">
                  <figure class="stage" :style="{'--ratio':1,'--zoom':zoom/100}">
                    <figcaption>送给模型的图</figcaption>
                    <div class="stage-image checker"><img :src="url+'/atlases/'+sheet.id+'/preview?v='+(sheet.capture||'layout')" alt="送给模型的图"></div>
                  </figure>
                  <figure class="stage" :style="{'--ratio':1,'--zoom':zoom/100}">
                    <figcaption>模型生成的图</figcaption>
                    <div class="stage-image checker">
                      <img v-if="atlasReady(sheet)" :src="atlasResult(sheet)" alt="模型生成的图">
                      <span v-else>这一张还没有模型返回的图</span>
                    </div>
                  </figure>
                </div>
              </section>
            </div>
            <template v-else-if="placedCompareOpen">
              <figure class="stage" :style="{'--ratio':ratio,'--zoom':zoom/100}">
                <figcaption>原图</figcaption>
                <div class="stage-image"><img :src="url+'/source'" alt="原图"></div>
              </figure>
              <figure class="stage" :style="{'--ratio':ratio,'--zoom':zoom/100}">
                <figcaption>图集拆分拼回</figcaption>
                <div class="stage-image checker">
                  <img v-if="atlasPlacedReady" :src="atlasPlacedUrl" alt="图集拆分拼回">
                  <span v-else>还没有可以摆回去的图集拆分</span>
                </div>
              </figure>
            </template>
            <template v-else>
              <figure v-for="view in stageViews" :key="view" class="stage" :style="{'--ratio':ratio,'--zoom':zoom/100}">
                <figcaption v-if="compareOpen">{{view==='source'?'原图':'重组预览'}}</figcaption>
                <div class="stage-image" :class="{'reveal-markers':annotatedSource&&revealing}">
                  <img :src="view==='source'?url+'/source':preview" :alt="view==='source'?'原图':'重组预览'">
                  <template v-if="view==='source'">
                    <button v-for="marker in annotatedSource&&annotations?sourceMarkers:[]" :key="marker.id"
                      class="canvas-hit recognition-marker" :class="[marker.state,{backdrop:marker.backdrop,visible:selected===marker.id||selected===marker.asset}]"
                      :style="marker.style" :aria-label="marker.label" :aria-pressed="selected===marker.id||selected===marker.asset"
                      :title="marker.label" @click="selectMarker(marker.id)"/>
                  </template>
                  <template v-else>
                    <button v-for="layer in previewLayers" :key="layer.instanceId" class="canvas-hit"
                      :class="{visible:selected===layer.instanceId}" :style="location(layer)" :aria-label="layerLabel(layer)"
                      @click="selectAsset(layer.instanceId)"/>
                  </template>
                </div>
              </figure>
            </template>
          </div>
        </section>
        <section v-if="galleryOpen" class="asset-shelf" aria-labelledby="result-assets">
          <div class="work-head">
            <div class="shelf-heading"><h2 id="result-assets"><Layers :size="19"/>独立美术资源</h2><small>{{assets.length}} 项已发布<span v-if="task.planned"> / 计划 {{task.planned}} 项</span></small></div>
            <div class="shelf-controls">
              <label><Search :size="16"/><input v-model="search" aria-label="搜索资产" placeholder="搜索资产名称…"></label>
              <select v-model="category" aria-label="资产分类"><option value="">全部分类</option><option v-for="c in categories" :key="c" :value="c">{{labels[c]??c}}</option></select>
            </div>
          </div>
          <div v-if="atlasResults.length||soloResults.length||filteredCandidates.length" ref="galleryItems" class="shelf-groups">
            <section>
              <h3 class="shelf-group-title">图集混合拆分</h3>
              <div v-if="atlasResults.length||atlasCandidateResults.length" class="shelf-items">
                <button v-for="a in atlasResults" :key="'atlas-'+a.id" :class="{chosen:key===a.id&&atlasPick}" :aria-pressed="key===a.id&&atlasPick" :aria-label="'查看 '+markedName(a.label,true)" @click="selectAsset(a.id,true)">
                  <div class="checker similarity-preview"><img :src="a.atlasArt?atlasSprite(a):sprite(a.id)" alt="" loading="lazy"><SimilarityBadge v-if="a.atlasArt?a.atlasArt.similarity!=null:generatedAsset(a)" :score="a.atlasArt?.similarity??a.similarity"/></div><span :title="markedName(a.label,true)">{{markedName(a.label,true)}}</span><small>图集拆分 · {{labels[a.category]??a.category}}</small>
                </button>
                <button v-for="{asset,review} in atlasCandidateResults" :key="'atlas-candidate-'+review.id" class="candidate-card"
                  :class="{chosen:key===asset.id&&atlasPick}" :aria-pressed="key===asset.id&&atlasPick" :aria-label="'查看图集拆分 '+markedName(asset.label,true)" @click="selectAsset(asset.id,true)">
                  <div class="checker similarity-preview"><img :src="candidateSprite(asset.id,review.id)" alt="" loading="lazy"><SimilarityBadge :score="review.similarity"/></div>
                  <span :title="markedName(asset.label,true)">{{markedName(asset.label,true)}}</span><small>图集拆分 · 未通过</small>
                </button>
              </div>
              <p v-else class="shelf-note">还没有从图集裁出来的图。</p>
            </section>
            <section>
              <h3 class="shelf-group-title">独立生成</h3>
              <div class="shelf-items">
                <button v-for="a in soloResults" :key="a.id" :class="{chosen:key===a.id&&!atlasPick}" :aria-pressed="key===a.id&&!atlasPick" :aria-label="'查看 '+a.label" @click="selectAsset(a.id)">
                  <div class="checker similarity-preview"><img :src="sprite(a.id)" alt="" loading="lazy"><SimilarityBadge v-if="generatedAsset(a)" :score="a.similarity"/></div><span :title="a.label">{{a.label}}</span><small>{{labels[a.category]??a.category}}</small>
                </button>
                <button v-for="{asset,review} in soloCandidateResults" :key="'candidate-'+review.id" class="candidate-card"
                  :class="{chosen:key===asset.id}" :aria-pressed="key===asset.id" :aria-label="'查看候选 '+asset.label" @click="selectAsset(asset.id)">
                  <div class="checker similarity-preview"><img :src="candidateSprite(asset.id,review.id)" alt="" loading="lazy"><SimilarityBadge :score="review.similarity"/></div>
                  <span :title="asset.label">{{asset.label}}</span><small>{{quotaReview.has(asset.id)?'候选 · 等待审核':review.similarity==null?'候选 · 未评分':'候选 · 未通过'}}</small>
                </button>
              </div>
            </section>
          </div>
          <p v-else class="shelf-empty dim" role="status">{{assets.length||candidates.length?'没有匹配资产。':(isProducing?'首件素材发布后将在这里显示。':'暂无已发布资产。')}}</p>
        </section>
      </div>
      <div v-if="paired || !galleryOpen || approved || (task.status==='completed' && task.screenReview)" class="canvas-footer">
        <button v-if="task.status==='completed' && task.screenReview && !approved" class="dark-btn" :disabled="pending"
          @click="compareOpen&&!hidden.size?confirmScreen():showComparison()">{{compareOpen&&!hidden.size?'确认整屏版本 '+task.revision:'复核整屏版本 '+task.revision}}</button>
        <span v-else-if="approved">整屏版本 {{task.revision}} 已复核</span>
        <span v-if="showZoom && !atlasCompareOpen" class="canvas-size">原始画布 · {{task.size.join(' × ')}}</span>
        <span v-if="!annotatedSource&&(resultView==='preview'||compareOpen)&&previewRevision<task.revision">
          预览更新至版本 {{previewRevision}}
        </span>
        <button v-if="annotatedSource&&instances.length" class="marker-toggle" :aria-pressed="annotations" @click="annotations=!annotations">
          <Eye v-if="annotations" :size="16"/><EyeOff v-else :size="16"/>{{annotations?'隐藏识别标注':'显示识别标注'}}
        </button>
        <div v-if="showZoom" class="canvas-zoom">
          <button class="icon-btn" aria-label="缩小" @click="zoom=Math.max(50,zoom-10)"><Minus :size="17"/></button>
          <button class="icon-btn zoom" aria-label="重置缩放" @click="zoom=100">{{zoom}}%</button>
          <button class="icon-btn" aria-label="放大" @click="zoom=Math.min(200,zoom+10)"><Plus :size="17"/></button>
        </div>
      </div>
    </section>
    <section v-if="review" class="work-panel approval">
      <div class="work-head"><h2><Check :size="18"/>确认资产计划</h2><span>已占用 {{yuan(task.reserved)}} · 所选生产上限 {{yuan(selectedCost)}}</span></div>
      <section v-if="planWarnings.length" class="plan-warning-list" aria-label="待核对的图层">
        <strong v-if="planWarnings.some(warning=>warning.code==='unclear_asset')">{{planWarnings.length}} 处计划内容需核对</strong>
        <strong v-else>{{planWarnings.length}} 条图层需核对</strong>
        <ul>
          <li v-for="warning in planWarnings" :key="warning.code+warning.instanceId">
            <div>
              <p><span v-if="warning.assetId">{{plannedById.get(warning.assetId)?.label}} · </span>{{warning.message}}
                <span v-if="warning.assetId && excludeWarningAsset(warning)">初始设为排除。</span></p>
              <label v-for="layerId in warning.reviewLayers" :key="layerId">
                <input v-model="excludedLayers" type="checkbox" :value="layerId">排除补充图层 {{reviewLayerLabel(layerId)}}
              </label>
            </div>
            <button type="button" class="dark-btn" @click="locateWarning(warning.instanceId)">在原图中定位</button>
          </li>
        </ul>
      </section>
      <PlanEditor v-if="task.plan" :run="id" :assets="task.plan.assets" :layers="task.plan.layers"
                  :version="task.planVersion??0" :categories="labels" :pending="pending" @updated="applyTask"/>
      <div class="approval-items"><label v-for="a in task.plan?.assets" :key="a.id"><input type="checkbox" :value="a.id" v-model="excluded">排除 {{a.label}}</label></div>
      <form @submit.prevent="action('/approve',{excluded,excludedLayers,planVersion:task.planVersion??0})"><span>本次生产 {{task.planned-excluded.length}} 项</span><button class="primary" :disabled="pending||excluded.length>=task.planned">确认并开始生产</button></form>
    </section>
   </main>
   <section v-if="details" class="work-panel inspector" aria-labelledby="asset-details">
    <div class="work-head"><h2 id="asset-details"><Layers :size="19"/>资产详情</h2></div>
    <div v-if="art" class="inspector-body">
      <div class="inspector-previews">
        <figure v-if="current||!currentCandidate">
          <div class="inspector-image checker similarity-preview">
            <img v-if="current&&viewingAtlas" :src="atlasSprite(current)" :alt="markedName(current.label,true)">
            <img v-else-if="current" :src="sprite(current.id)" :alt="current.label">
            <span v-else>{{assetStage(key)||'尚无可用版本'}}</span>
            <SimilarityBadge v-if="viewingAtlas?current?.atlasArt?.similarity!=null:current&&generatedAsset(current)" :score="viewingAtlas?current?.atlasArt?.similarity:current?.similarity"/>
          </div>
          <figcaption v-if="currentCandidate">已发布</figcaption>
        </figure>
        <figure v-if="currentCandidate">
          <div class="inspector-image checker similarity-preview">
            <img :src="candidateSprite(key,currentCandidate.id)" :alt="art.label+' · 最近候选'">
            <SimilarityBadge :score="currentCandidate.similarity"/>
          </div>
          <figcaption>{{currentCandidate.atlas?'图集拆分 · 未通过':'最近候选'}}</figcaption>
        </figure>
      </div>
      <div class="inspector-meta">
        <div class="inspector-name">
          <h3>{{markedName(art.label, redoingAtlas||current?.provenance==='atlas')}}</h3>
          <span v-if="assetStage(key)" class="asset-stage">{{assetStage(key)}}</span>
        </div>
        <dl><div><dt>资产类型</dt><dd>{{labels[art.category]??art.category}}</dd></div><div><dt>图片尺寸</dt><dd>{{(viewingAtlas?current?.atlasArt?.size:art.size)?.join(' × ')??'待生产'}}</dd></div><div><dt>文件格式</dt><dd>{{art.opaque?'PNG':'RGBA PNG'}}</dd></div><div><dt>复用次数</dt><dd>{{related}} 个实例</dd></div><div><dt>交付版本</dt><dd>{{(viewingAtlas?current?.atlasArt?.version:current?.version)??'—'}}</dd></div><div><dt>来源</dt><dd>{{assetSource}}</dd></div></dl>
        <p v-if="task.failures[key]" class="status-text" role="status">{{task.failures[key]}}</p>
      </div>
      <div class="inspect-actions">
        <button class="primary" :disabled="!canRegenerate||pending" @click="dialog='regenerate'"><Sparkles/>AI 重新生成</button>
        <input ref="replaceFile" hidden type="file" accept="image/png" @change="replace">
        <button class="dark-btn" :disabled="pending||!canReplace" @click="replaceFile?.click()"><Upload/>上传替换素材</button>
        <a v-if="current&&generatedAsset(current)" class="dark-btn" :href="sprite(current.id)+'&marked=true&download=true'"><Download/>下载标注 PNG</a>
        <a v-if="current" class="dark-btn" :href="sprite(current.id)+'&download=true'"><Download/>下载原始 PNG</a>
        <a v-if="currentCandidate" class="dark-btn" :href="candidateSprite(key,currentCandidate.id)+'&marked=true&download=true'"><Download/>下载候选标注 PNG</a>
      </div>
    </div>
    <p v-else class="inspector-empty dim">{{task.status==='unavailable'?'已保存原图。配置服务端模型后可创建生产任务。':'选择一个资产查看详情。'}}</p>
   </section>
 </div>
 <p v-else-if="!error" class="work-loading">正在读取任务…</p>

 <div v-if="atlasView" class="modal-backdrop" @click.self="atlasView=null">
   <section class="work-panel modal atlas-modal" role="dialog" aria-modal="true" aria-label="图集拼合预览">
    <div class="work-head"><h2>{{atlasView.canvas}}×{{atlasView.canvas}} · {{atlasView.cells.length}} 张</h2><button class="icon-btn" aria-label="关闭" @click="atlasView=null"><X :size="20"/></button></div>
    <div class="modal-body"><div class="checker atlas-stage"><img :src="url+'/atlases/'+atlasView.id+'/preview'" alt="图集拼合预览"></div><p>这是原图裁块按记录位置拼出来的，还没有交给生图。</p></div>
   </section>
 </div>
 <div v-if="dialog" class="modal-backdrop" @click.self="dialog=''">
   <section class="work-panel modal" role="dialog" aria-modal="true" :aria-label="dialog==='export'?'导出资源包':'单资产重新生成'">
    <div class="work-head"><h2>{{dialog==='export'?'导出资源包':'单资产重新生成'}}</h2><button class="icon-btn" aria-label="关闭" @click="dialog=''"><X :size="20"/></button></div>
    <div class="modal-body" v-if="dialog==='export'"><p v-if="task?.fixture" class="status-text">测试素材，仅用于集成验证。</p><p>{{task?.scope==='screen'?(approved?'导出已通过整屏复核的版本。':task.screenReview?'当前导出为待复核草稿。':'本次交付为整屏计划。'):'本次交付为子区计划。'}}{{task?.status==='partial'?'已验收资产可下载，包内附缺件清单。':''}}</p>
      <label v-for="[value,label] in [['png','透明 PNG'],['manifest','Manifest JSON'],['standard','标准工程包'],['unity','Unity UGUI 工程导入包']]" :key="value"><input type="radio" v-model="format" :value="value">{{label}}</label>
      <a class="primary" :href="url+'/export?format='+format+(approved?'&reviewed='+task?.revision:'')" @click="dialog=''"><Download/>下载</a>
    </div>
    <form class="modal-body" v-else @submit.prevent="regenerate"><p>{{redoingAtlas?markedName(art?.label??'',true):art?.label}} · 影响 {{related}} 个实例。{{redoHint}}</p><div class="regenerate-previews"><figure><div class="checker"><img :src="url+'/assets/'+key+'/reference'" alt="原图局部参考"></div><figcaption>原图局部参考</figcaption></figure><figure v-if="current"><div class="checker similarity-preview"><img :src="viewingAtlas?atlasSprite(current):sprite(current.id)" :alt="redoingAtlas?markedName(current.label,true):'当前独立资产'"><SimilarityBadge v-if="viewingAtlas?current.atlasArt?.similarity!=null:generatedAsset(current)" :score="viewingAtlas?current.atlasArt?.similarity:current.similarity"/></div><figcaption>{{redoingAtlas?'图集混合拆分':'当前独立资产'}}</figcaption></figure></div><label for="redo-notes">补充修改要求</label><textarea id="redo-notes" v-model="notes" maxlength="200" rows="3"/><button class="primary" :disabled="pending"><Sparkles/>开始重做</button></form>
   </section>
 </div>
</div>
</template>


<style scoped>
.call-notice{display:grid;gap:8px;overflow-wrap:anywhere;font-size:13px;line-height:1.5}.call-notice p{margin:0}.call-notice a:not(.primary){color:#b8bcff}.call-notice code{user-select:all}
.cancel-recovery{margin:0 12px 6px;justify-items:start}
</style>
