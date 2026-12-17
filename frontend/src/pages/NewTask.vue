<script setup lang="ts">
import { computed,onBeforeUnmount,onMounted,ref } from 'vue'
import { useRoute,useRouter } from 'vue-router'
import { Layers, ImageIcon, FolderOpen, Settings, Sparkles, SlidersHorizontal, Upload, Trash2, Info, CloudUpload } from 'lucide-vue-next'
import { api,apiResponse,type Project,type Health,type ScreenDetails,type Work } from '../services'
import { createImageTask, imageInputError, imageTaskName } from '../taskInput'
const route=useRoute(), router=useRouter()
const screenId=typeof route.query.screen==='string'?route.query.screen:''
const sourceId=typeof route.query.source==='string'?route.query.source:''
const linkedScreen=ref<ScreenDetails>(), loadingSource=ref(false)
const file=ref<File>(), imageUrl=ref(''), size=ref<number[]>([]), fileInput=ref<HTMLInputElement>()
const projects=ref<Project[]>([]), project=ref(''), newProject=ref(false), projectName=ref('')
const name=ref(''), notes=ref(''), mode=ref('professional')
const error=ref(''), busy=ref(false), dragging=ref(false), health=ref<Health>()
const ready=computed(()=>file.value&&name.value.trim()&&(project.value||projectName.value.trim())&&!busy.value&&!loadingSource.value&&(!screenId||!!linkedScreen.value))
onMounted(async()=>{
  try {
    [projects.value,health.value]=await Promise.all([api<Project[]>('/projects'),api<Health>('/health')])
    project.value=projects.value.find(p=>p.id===route.query.project)?.id??projects.value[0]?.id??''
    newProject.value=!project.value
    if(screenId){
      if(!project.value || project.value!==route.query.project)throw new Error('未找到指定项目。')
      linkedScreen.value=await api<ScreenDetails>('/projects/'+project.value+'/screens/'+screenId)
      name.value=linkedScreen.value.name
      if(sourceId){
        const original=await api<Work>('/runs/'+sourceId)
        if(original.project!==project.value||(original.screenId??original.id)!==screenId)
          throw new Error('指定原图不属于当前界面。')
        name.value=original.name
        mode.value='professional'
        await loadSource(sourceId)
      }
    }
  } catch(e) { error.value=(e as Error).message }
})
onBeforeUnmount(()=>{ if(imageUrl.value) URL.revokeObjectURL(imageUrl.value) })
function select(incoming?:File) {
  if(!incoming)return
  const validation=imageInputError(incoming)
  if(validation){error.value=validation;return}
  remove(); error.value=''
  file.value=incoming; imageUrl.value=URL.createObjectURL(incoming)
  if(!name.value) name.value=imageTaskName(incoming)
}
function remove(){
  if(imageUrl.value) URL.revokeObjectURL(imageUrl.value)
  imageUrl.value='';file.value=undefined;size.value=[]
}
async function loadSource(run:string){
  loadingSource.value=true; error.value=''
  try{
    const blob=await (await apiResponse('/runs/'+run+'/source')).blob()
    select(new File([blob],'source.png',{type:'image/png'}))
  }catch(e){error.value=(e as Error).message}finally{loadingSource.value=false}
}
function fromInput(event:Event){const input=event.target as HTMLInputElement; select(input.files?.[0]);input.value=''}
function dimensions(event:Event){const img=event.target as HTMLImageElement;size.value=[img.naturalWidth,img.naturalHeight]}
function drop(event:DragEvent){dragging.value=false;select(event.dataTransfer?.files[0])}
async function start(){
  if(!file.value||!ready.value)return
  busy.value=true;error.value=''
  try{
    if(!project.value){
      const row=await api<Project>('/projects',{name:projectName.value});project.value=row.id
      projects.value.push(row);newProject.value=false
    }
    const result=await createImageTask(project.value,file.value,name.value,mode.value,notes.value,screenId)
    await router.push('/tasks/'+result.id)
  }catch(e){error.value=(e as Error).message}finally{busy.value=false}
}
</script>
<template>
<main class="light-main create-main">
  <h1><Layers/> UI 智能分层</h1>
  <p class="subtitle">上传高保真设计图，AI 分析界面元素，生成独立美术资源与分层数据。</p>
  <form class="create-grid" @submit.prevent="start">
    <section class="card upload-card">
      <h2><ImageIcon/>上传游戏 UI 设计图</h2>
      <input ref="fileInput" hidden type="file" accept="image/png,image/jpeg,image/webp" @change="fromInput">
      <div class="upload-frame" :class="{dragging}" @dragover.prevent="dragging=true" @dragleave.prevent="dragging=false" @drop.prevent="drop">
        <img v-if="imageUrl" :src="imageUrl" alt="已选的游戏 UI 原图" @load="dimensions" @error="remove();error='图片无法预览。'">
        <button v-else type="button" class="upload-empty" @click="fileInput?.click()"><CloudUpload :size="43"/><strong>拖拽或点击上传游戏 UI 设计图</strong><span>PNG、JPG、WebP · 上限 16 MB</span></button>
      </div>
      <div v-if="imageUrl" class="image-meta"><ImageIcon :size="18"/> 原始图片 · {{size.join(' × ')}}
        <button aria-label="移除图片" class="plain" type="button" @click="remove"><Trash2 :size="17"/>移除</button>
      </div>
      <div class="upload-actions">
        <button v-if="imageUrl" type="button" class="outline" @click="fileInput?.click()"><Upload/>更换图片</button>
        <button type="button" class="neutral" @click="fileInput?.click()"><FolderOpen/>选择本地图片</button>
        <button v-if="linkedScreen" type="button" class="outline" :disabled="loadingSource||busy" @click="loadSource(linkedScreen.latest.id)">沿用上次原图</button>
      </div>
      <p class="helper center">支持 PNG、JPG、WebP 格式，建议分辨率不低于 1280 × 720</p>
    </section>
    <section class="card setting-card">
      <h2><Settings/>任务设置</h2>
      <label for="project">所属项目</label>
      <select id="project" v-model="project" :disabled="!!screenId" @change="newProject=!project">
        <option value="">新建项目</option><option v-for="p in projects" :key="p.id" :value="p.id">{{p.name}}</option>
      </select>
      <input v-if="newProject" v-model="projectName" class="input" maxlength="100" placeholder="输入项目名称" aria-label="项目名称">
      <p v-if="linkedScreen" class="helper">关联界面 <RouterLink :to="'/projects/'+project+'/screens/'+screenId">{{linkedScreen.name}}</RouterLink></p>
      <label for="screen">{{screenId?'任务名称':'界面名称'}}</label><input id="screen" v-model="name" class="input" maxlength="100" placeholder="例如：背包界面">
      <fieldset><legend>生产模式</legend>
        <label class="mode" :class="{active:mode==='quick'}"><input type="radio" value="quick" v-model="mode"><Sparkles/><span><strong>一键智能拆分</strong><small>分析完成后自动生产全部计划资产。</small></span></label>
        <label class="mode" :class="{active:mode==='professional'}"><input type="radio" value="professional" v-model="mode"><SlidersHorizontal/><span><strong>专业拆分模式</strong><small>查看唯一资产、实例和预估消耗后再开始生产。</small></span></label>
      </fieldset>
      <label for="notes">补充要求 <span class="muted">（选填）</span></label>
      <div class="notes"><textarea id="notes" maxlength="200" rows="3" v-model="notes" placeholder="例如：只拆分背包面板和道具，不需背景场景。"/><small>{{notes.length}} / 200</small></div>
      <p v-if="health?.fixture" class="warning"><Info :size="16"/>自动化测试环境，输出为测试素材。</p>
      <p v-else-if="health&&!health.provider" class="warning"><Info :size="16"/>真实模型服务未配置。可上传原图并打开工作台。</p>
      <p v-if="error" role="alert" class="error-line">{{error}}</p>
      <button :disabled="!ready" class="primary create-submit"><Sparkles/>{{busy?'正在提交':health&&!health.provider?'保存原图并打开工作台':'开始智能分析'}}</button>
      <p class="helper center"><Info :size="15"/> 按整张截图规划，可在确认时调整生产范围。</p>
    </section>
  </form>
</main>
</template>
