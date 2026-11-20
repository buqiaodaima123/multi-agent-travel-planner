let workspaceCsrf = '';
function workspaceFetch(path, options = {}) {
  const headers = new Headers(options.headers || {});
  if (workspaceCsrf && !['GET', 'HEAD', 'OPTIONS'].includes((options.method || 'GET').toUpperCase())) headers.set('X-CSRF-TOKEN', workspaceCsrf);
  return fetch(path, {...options, headers});
}
const { createApp, ref, reactive, computed, onMounted, onBeforeUnmount, nextTick, watch } = Vue;
  const STAGE_LABELS = {
    collecting: '补充需求',
    awaiting_requirements_confirmation: '待确认需求',
    planning: '规划中',
    awaiting_plan_confirmation: '方案已就绪',
    accepted: '行程已保存',
    awaiting_proposal_confirmation: '待确认修改',
    failed: '失败',
    cancelled: '已取消'
  };
  const PACES = { relaxed: '轻松', balanced: '适中', intensive: '紧凑' };
  const TYPE_LABELS = { sight: '景点', meal: '餐饮', transfer: '接驳', transport: '交通', hotel: '酒店', rest: '休息' };
  const FACT_LABELS = { tool_fact: '工具事实', fixture: '演示数据', model_estimate: '模型估算', user_document: '用户文档', unverified: '未核验' };
  const ITEM_ICONS = { sight: '◈', meal: '◌', transfer: '→', transport: '✈', hotel: '⌂', rest: '☕' };

  function todayPlus(days) {
    const d = new Date();
    d.setDate(d.getDate() + days);
    return d.toISOString().slice(0, 10);
  }

  const TripPhoto = {
    props: ['photo', 'variant'], emits: ['select', 'failed'],
    template: `<figure class="trip-photo" :class="'trip-photo--' + variant">
      <button class="trip-photo-image" @click="$emit('select', photo)" :aria-label="'查看' + photo.label + '配图大图'">
        <img :src="variant === 'cover' ? photo.regular : photo.thumb" :alt="photo.alt" loading="lazy" decoding="async" @error="$emit('failed', photo.id)" />
        <span class="photo-zoom">查看大图 ↗</span>
      </button>
      <figcaption><span>{{ photo.notice }}</span><span>摄影 <a :href="photo.photographer_url" target="_blank" rel="noopener noreferrer">{{ photo.photographer }}</a> / <a :href="photo.source_url" target="_blank" rel="noopener noreferrer">Unsplash</a></span></figcaption>
    </figure>`
  };

  // 地点与高德底图统一使用 GCJ-02，避免切换底图后标记产生偏移。
  function mapPoint(p) {
    return [Number(p.lat),Number(p.lon)];
  }
  const TripMap = {
    props:['items', 'selectedId'], emits:['select'],
    template:`<div class="trip-map-wrap"><div ref="host" class="trip-map" aria-label="每日行程位置与游览顺序地图"></div>
      <div v-if="mapError" class="map-feedback" role="alert"><strong>底图暂时未能加载</strong><p>{{ mapError }}</p><button @click="loadBasemap">重新加载底图</button></div>
      <div v-else-if="mapLoading" class="map-loading" role="status"><span class="spinner"></span> 正在加载高德底图…</div>
      <div v-else-if="!pointCount" class="map-empty"><strong>等待地点信息</strong><span>有坐标的安排会显示在这里</span></div>
      <p class="map-note">高德底图 · 数字表示地点顺序，虚线为行程示意，并非导航路线</p></div>`,
    setup(props,{emit}) {
      const host=ref(null),pointCount=ref(0),mapError=ref(''),mapLoading=ref(true);
      let map=null,layer=null,observer=null,basemap=null,basemapUrl='',controller=null,refreshTimer=null,loadVersion=0;
      let markers=[];
      function scheduleBasemap(){
        clearTimeout(refreshTimer);loadVersion++;controller?.abort();
        if(!host.value?.clientWidth||!host.value?.clientHeight)return;
        refreshTimer=setTimeout(loadBasemap,180);
      }
      async function loadBasemap(){
        clearTimeout(refreshTimer);
        if(!map||!host.value?.clientWidth||!host.value?.clientHeight)return;
        const version=++loadVersion;
        controller?.abort();const ownController=new AbortController();controller=ownController;
        const timeout=setTimeout(()=>ownController.abort(),15000);
        mapLoading.value=true;mapError.value='';let objectUrl='';
        try{
          const size=map.getSize(),zoom=map.getZoom(),center=map.getCenter();
          // 官方静态图上限 1024 像素；大视口使用低一级底图覆盖同一范围。
          const downsample=Math.max(0,Math.ceil(Math.log2(Math.max(size.x,size.y)/1024)));
          const factor=2**downsample,width=Math.max(64,Math.ceil(size.x/factor)),height=Math.max(64,Math.ceil(size.y/factor));
          const middle=map.project(center,zoom),half=L.point(width*factor/2,height*factor/2);
          const bounds=L.latLngBounds(map.unproject(middle.subtract(half),zoom),map.unproject(middle.add(half),zoom));
          const params=new URLSearchParams({lon:center.lng.toFixed(6),lat:center.lat.toFixed(6),zoom:Math.max(1,zoom-downsample),width,height});
          const response=await workspaceFetch('/api/map/image?'+params,{signal:ownController.signal});
          if(!response.ok){
            const data=await response.json().catch(()=>null);
            throw new Error(data?.error?.message||'暂时无法连接地图服务，请重试');
          }
          objectUrl=URL.createObjectURL(await response.blob());
          const image=new Image();image.src=objectUrl;await image.decode();
          if(version!==loadVersion||!map)return;
          basemap?.remove();if(basemapUrl)URL.revokeObjectURL(basemapUrl);
          basemap=L.imageOverlay(objectUrl,bounds,{pane:'tilePane',interactive:false}).addTo(map);
          basemapUrl=objectUrl;objectUrl='';
        }catch(error){
          if(version===loadVersion&&map)mapError.value=ownController.signal.aborted?'地图加载超时，请重试':error.message||'地图加载失败，请重试';
        }finally{
          clearTimeout(timeout);if(objectUrl)URL.revokeObjectURL(objectUrl);
          if(version===loadVersion)mapLoading.value=false;
        }
      }
      function markerIcon(index,active){
        return L.divIcon({className:'trip-map-marker'+(active?' is-selected':''),html:'<span>'+(index+1)+'</span>',iconSize:[30,30],iconAnchor:[15,15]});
      }
      function draw(){
        if(!map)return;layer.clearLayers();markers=[];
        const points=(props.items||[]).filter(i=>i.location&&i.location.lat!=null&&i.location.lon!=null&&!['transport','transfer'].includes(i.type));
        pointCount.value=points.length;
        const coords=points.map(i=>mapPoint(i.location));
        if(coords.length>1)L.polyline(coords,{color:'#596bdb',weight:3,dashArray:'6 8',opacity:.8}).addTo(layer);
        points.forEach((item,index)=>{
          const label=document.createElement('span');label.textContent=(index+1)+'. '+item.title;
          const marker=L.marker(coords[index],{icon:markerIcon(index,props.selectedId===item.id)})
            .bindTooltip(label).on('click',()=>emit('select',item.id)).addTo(layer);
          markers.push({id:item.id,marker,index});
        });
        if(coords.length)map.fitBounds(L.latLngBounds(coords).pad(.2),{maxZoom:14});
        else map.setView([35.8,104.2],4);
      }
      onMounted(()=>{
        map=L.map(host.value,{scrollWheelZoom:false,minZoom:3,maxZoom:17});
        map.attributionControl.addAttribution('© <a href="https://amap.com" target="_blank" rel="noopener">高德地图</a>');
        map.on('moveend',scheduleBasemap);
        layer=L.layerGroup().addTo(map);draw();
        observer=new ResizeObserver(()=>{
          if(!map||!host.value?.clientWidth||!host.value?.clientHeight)return;
          map.invalidateSize();draw();scheduleBasemap();
        });observer.observe(host.value);
      });
      watch(()=>JSON.stringify(props.items),draw);
      watch(()=>props.selectedId,id=>{
        markers.forEach(entry=>{
          const active=entry.id===id;
          entry.marker.setIcon(markerIcon(entry.index,active));
          entry.marker.setZIndexOffset(active?500:0);
          if(active){map.panTo(entry.marker.getLatLng(),{animate:false});entry.marker.openTooltip();}
          else entry.marker.closeTooltip();
        });
      });
      onBeforeUnmount(()=>{loadVersion++;clearTimeout(refreshTimer);controller?.abort();observer?.disconnect();map?.remove();map=null;if(basemapUrl)URL.revokeObjectURL(basemapUrl);});
      return {host,pointCount,mapError,mapLoading,loadBasemap};
    }
  };

  createApp({
    components: { TripPhoto, TripMap },
    setup() {
      const authRequired=ref(false),authUser=ref(null),authReady=ref(false),authBusy=ref(false),authError=ref(''),authMode=ref('login');
      const authForm=reactive({username:'',password:''});
      const sharedTripIds=ref([]),invitations=ref([]),collabMembers=ref([]),collabProposals=ref([]),collabError=ref('');
      const inviteName=ref(''),proposalNote=ref(''),proposalBudget=ref('');
      const proposalKind=ref('itinerary'),proposalDays=ref([]),collabBusy=ref(false);
      const isSharedTrip=computed(()=>sharedTripIds.value.includes(selectedId.value));
      async function loadCollaboration(){
        if(!authRequired.value||!authUser.value)return;
        invitations.value=await request('/api/collab/invites');
        const shared=await request('/api/collab/trips');sharedTripIds.value=shared.map(t=>t.id);
        trips.value=[...trips.value.filter(t=>!sharedTripIds.value.includes(t.id)),...shared.map(t=>({...t,stage:'accepted',title:t.title+' · '+t.owner+' 分享'}))];
      }
      async function loadTripCollaboration(){
        const id=selectedId.value;if(!authRequired.value||!id)return;
        try{const [members,proposals]=await Promise.all([request('/api/collab/trips/'+id+'/members'),request('/api/collab/trips/'+id+'/proposals')]);if(selectedId.value===id){collabMembers.value=members;collabProposals.value=proposals;}}catch(e){if(selectedId.value===id)collabError.value=e.message;}
      }
      async function collabAction(path,body){
        if(collabBusy.value)return false;collabBusy.value=true;
        collabError.value='';try{await request(path,{method:'POST',...(body?{body:JSON.stringify(body)}:{})});await loadTrips();await loadCollaboration();await loadTripCollaboration();if(selectedId.value)await refresh();return true;}
        catch(e){collabError.value=e.message;await loadTripCollaboration();return false;}finally{collabBusy.value=false;}
      }
      async function sendInvite(){if(!inviteName.value.trim()||!selectedId.value)return;await collabAction('/api/collab/trips/'+selectedId.value+'/invites',{username:inviteName.value.trim()});inviteName.value='';}
      async function acceptInvite(id){await collabAction('/api/collab/invites/'+id+'/accept');}
      async function sendCollabProposal(){
        if(!proposalNote.value.trim()){collabError.value='请填写修改要求与理由';return;}
        const body={note:proposalNote.value.trim(),kind:proposalKind.value};
        if(proposalKind.value==='itinerary'){
          if(!proposalDays.value.length){collabError.value='请先选择要修改的日期，例如第二天';return;}
          body.scopeDayIndexes=[...proposalDays.value];body.baseVersionId=view.value?.accepted_version?.id;
        }else{if(!(Number(proposalBudget.value)>0)){collabError.value='请填写大于0的预算';return;}body.requirements={budget:Number(proposalBudget.value)};}
        if(await collabAction('/api/collab/trips/'+selectedId.value+'/proposals',body)){proposalNote.value='';proposalBudget.value='';proposalDays.value=[];notify('修改建议已提交，等待创建者审核。');}
      }
      async function decideCollabProposal(id,decision,body){await collabAction('/api/collab/trips/'+selectedId.value+'/proposals/'+id+'/'+decision,body);}
      function collabStatus(proposal){
        if(proposal.taskStatus==='cancelling')return '正在取消';
        if(proposal.status==='planning'&&proposal.taskStatus==='queued')return '局部方案正在排队';
        return {pending:'待创建者审核',approved:'已采纳为条件，等待更新方案',applying:'正在提交规划',planning:'正在生成局部方案',reviewing:'差异方案已生成，待创建者确认',saved:'已保存新版本',cancelled:'已取消，保留原方案',failed:'未完成，原方案保留',stale:'正式版本已更新，需重新生成',rejected:'创建者已拒绝'}[proposal.status]||proposal.status;
      }
      function collabScope(proposal){return proposal.kind==='itinerary'?'只改第 '+(proposal.request.scope_day_indexes||[]).map(i=>i+1).join('、')+' 天 · 基于 v'+proposal.request.base_version_number+' · 其他日期、酒店与锁定项保留':'预算建议 '+money(proposal.request?.budget);}
      async function refreshSession(){const data=await request('/api/auth/session');workspaceCsrf=data.csrfToken;authUser.value=data.user;}
      async function loadWorkspace(){
        if(authRequired.value){const config=await request('/api/config');health.value={...health.value,...config};}
        await loadTrips();await loadCollaboration();const saved=new URLSearchParams(window.location.hash.slice(1)).get('trip');if(saved)await selectTrip(saved);
      }
      async function authenticate(){
        authBusy.value=true;authError.value='';
        try{
          if(authMode.value==='register')await request('/api/auth/register',{method:'POST',body:JSON.stringify(authForm)});
          await request('/api/auth/login',{method:'POST',body:JSON.stringify(authForm)});
          authForm.password='';await refreshSession();await loadWorkspace();
        }catch(e){authError.value=e.message;}finally{authBusy.value=false;}
      }
      async function logout(){
        try{await request('/api/auth/logout',{method:'POST'});startNew();trips.value=[];sharedTripIds.value=[];invitations.value=[];authUser.value=null;await refreshSession();}catch(e){notify(e.message,'error');}
      }
      const trips = ref([]);
      const selectedId = ref('');
      const view = ref(null);
      const events = ref([]);
      const taskTrace = ref(null), traceTaskId = ref(''), traceError = ref('');
      let traceRequest = 0;
      watch(selectedId, () => { traceRequest++; taskTrace.value=null; traceTaskId.value=''; traceError.value=''; });
      async function loadTaskTrace() {
        const trip = selectedId.value, task = traceTaskId.value, requestId = ++traceRequest;
        if (!task || !trip) { taskTrace.value=null; traceError.value=''; return; }
        try {
          const result = await request('/api/trips/'+encodeURIComponent(trip)+'/tasks/'+encodeURIComponent(task)+'/trace');
          if (traceRequest===requestId) { taskTrace.value=result; traceError.value=''; }
        } catch(e) {
          if (traceRequest===requestId) { taskTrace.value=null; traceError.value=e.message; }
        }
      }
      function traceDuration(ms) {
        return ms==null?'暂无记录':ms<1000?ms+' ms':(ms/1000).toFixed(2)+' s';
      }
      function tracePhase(event) {
        return ({submitted:'提交',publish:'队列投递',claimed:'Worker 领取',taken_over:'Worker 接管',
          checkpoint_recovered:'从检查点恢复',node_started:'节点开始',node_finished:'节点结束',
          tool_finished:'工具结束',finished:'执行结束',cancel_requested:'请求取消',published_version:'正式版本保存'})[event.phase] || event.phase;
      }
      const slowestTrace = computed(() => {
        const completed = (taskTrace.value?.events || []).filter(event => ['node_finished','tool_finished'].includes(event.phase));
        return ['node_finished','tool_finished'].map(phase => completed.filter(event=>event.phase===phase)
          .sort((first, second)=>second.duration_ms-first.duration_ms)[0]).filter(Boolean);
      });
      const activeTab = ref('itinerary');
      const busy = ref(false);
      const notice = ref('');
      const noticeType = ref('');
      const showCreate = ref(true);
      const detailsOpen = ref(false);
      const selectedDay = ref(0);
      const selectedItemId = ref('');
      const routePanelOpen = ref(true);
      const transportMode = ref('all');
      const candidateBudget = ref('all');
      const candidatePages = reactive({outbound:null, return:null});
      const candidateErrors = reactive({outbound:'',return:''});
      const candidateLoading = reactive({outbound:false,return:false});
      const candidateTokens = {outbound:0,return:0};
      async function loadCandidates(direction,delta=0) {
        const tripId=selectedId.value;
        if (!tripId) return;
        const token=++candidateTokens[direction];
        const offset=Math.max(0,(candidatePages[direction]?.offset||0)+delta);
        candidateLoading[direction]=true; candidateErrors[direction]='';
        try {
          const params=new URLSearchParams({direction,route_type:transportMode.value,budget:candidateBudget.value,offset,limit:20});
          const data=await request('/api/trips/'+tripId+'/transport-candidates?'+params);
          if(token===candidateTokens[direction] && tripId===selectedId.value) candidatePages[direction]=data;
        } catch(e) { if(token===candidateTokens[direction]) candidateErrors[direction]='完整候选暂未读取成功：'+e.message; }
        finally { if(token===candidateTokens[direction]) candidateLoading[direction]=false; }
      }
      const focusedEvidence = ref([]);
      const createIntent = ref('itinerary');
      const showReqEdit = ref(false);
      const answer = ref('');
      const revisionText = ref('');
      const review = ref(null);
      const evidenceFilter = ref('all');
      const health = ref(null);
      const chatText = ref('');
      const chatError = ref('');
      const exportOpen = ref(false);
      const exporting = ref(false);
      const exportError = ref('');
      const editorOpen=ref(false),editorError=ref(''),editorSaving=ref(false),editorItems=ref([]),poiCandidates=ref([]),newPoi=ref('');
      let editorTarget='',editorDayIndex=0;
      const photoAssets = ref({});
      const photoPending = ref({});
      const photoFailures = ref({});
      const selectedPhoto = ref(null);
      const largePhotoFailed = ref(false);
      const photoDialog = ref(null);
      let photoGeneration = 0, photoContext = '';
      const optimisticMessage = ref('');
      const conversation = ref(null);
      const historyRows = ref([]);
      const historyLoading = ref(false);
      const historyError = ref('');
      const historyMore = ref(false);
      const sidebarOpen = ref(false);
      const sidebarCollapsed = ref(false);
      const drawerOpen = ref(false);
      const resultTab = ref('itinerary');
      const resultScroll = ref(null);
      const mobilePanel = ref('chat');
      const showPlan = ref(true);
      const composerMode = ref('message');
      const attachment = ref(null);
      const quickDates = reactive({start: '', end: '', earliest: '', latest: ''});
      const datesOpen = ref(false);
      let historyCursor = 0;
      watch(()=>[selectedId.value,resultTab.value,transportMode.value,candidateBudget.value,
        view.value?.trip?.last_run_id,JSON.stringify(view.value?.transport?.outbound?.audit||{}),
        JSON.stringify(view.value?.transport?.return?.audit||{})].join('|'),()=>{
        candidatePages.outbound=null; candidatePages.return=null;
        if(resultTab.value==='transport') {loadCandidates('outbound');loadCandidates('return');}
      });
      watch(resultTab, () => {
        // 切换费用/交通后从内容顶部阅读，不能继承上一页的长行程滚动位置。
        // 滚动容器不变，先复位，再让地图定位在 DOM 更新后滚到目标条目。
        if (resultScroll.value) resultScroll.value.scrollTop = 0;
      });
      watch(selectedDay, async () => {
        await nextTick();
        if (resultScroll.value) resultScroll.value.scrollTop = 0;
      });

      // 历史仅投影用户交流与真实处理结果；工具调用、JSON 和后台运行日志不混入对话。
      const chatMessages = computed(() => {
        const rows = historyRows.value;
        const messages = [];
        const userIds = new Set(rows.filter(row => ['user_request', 'user_export_request'].includes(row.kind)).map(row => row.id));
        for (const row of rows) {
          const c = row.content || {};
          let text = '', role = 'assistant';
          if (row.kind === 'user_request') { text = c.message || ''; role = 'user'; }
          else if (row.kind === 'user_export_request') { role = 'user'; text = '导出' + (c.format === 'pdf' ? ' PDF 行程' : '行程长图'); }
          else if (row.kind === 'export_result') text = '第' + c.version_number + '版行程已生成' + (c.format === 'pdf' ? ' PDF' : '长图') + '，可以在浏览器下载记录中查看和分享。';
          else if (row.kind === 'user_itinerary_edit') {role='user';text='编辑第'+(c.day_index+1)+'天的安排';}
          else if (row.kind === 'condition_reply') text=c.message;
          else if (row.kind === 'itinerary_update') text=c.summary;
          else if (row.kind === 'user_decision' && !userIds.has(row.parent_id)) {
            role = 'user';
            text = ({confirm:'确认需求，开始规划', accept:'接受这份方案', cancel:'取消本次操作', edit:'修改旅行条件'})[(c.decision || {}).action] || '';
          } else if (row.kind === 'user_requirements_patch') { role = 'user'; text = '更新旅行条件'; }
          else if (row.kind === 'system_suggestion') {
            const latest = rows.filter(item => item.kind === 'system_suggestion').at(-1);
            if (row.id === latest?.id && c.type === view.value?.pending_action?.type) continue;
            if (c.type === 'requirements_confirmation') continue;
            const labels = {clarification:'还需要补充一点信息：', requirements_confirmation:'旅行条件已整理好。确认后，我就开始查询和规划。',
              plan_confirmation:'行程已生成，可以查看每天的安排和费用，继续调整，或导出带走。',
              proposal_confirmation:'修改提案已生成。先查看调整范围和费用变化，再决定是否应用。'};
            text = labels[c.type] || c.message || c.title || '';
            if ((c.questions || []).length) text += '\n' + c.questions.map(q => '• ' + q).join('\n');
          } else if (row.kind === 'workflow_result') {
            const outcome = c.outcome || {};
            if (outcome.action === 'accepted') text = '行程已保存' + (outcome.version_number ? '，当前为第 ' + outcome.version_number + ' 版' : '') + '。之后可以继续修改或重新导出。';
            else if (outcome.action === 'cancelled') text = c.accepted_version_id ? '已取消本次操作，保留原来的正式行程。' : '已取消这份草案，没有保存为正式行程。';
          } else if (row.kind === 'user_review_request') { role = 'user'; text = '帮我检查这份攻略'; }
          else if (row.kind === 'review_result') text = c.summary || (row.status === 'failed' ? '攻略评审没有完成，请查看提示后重试。' : '攻略评审已完成，可打开资料查看结论。');
          if (text) messages.push({id: row.id, role, text, time: row.created_at});
        }
        return messages;
      });
      const planning = computed(() => !!view.value?.execution?.running);
      const queueStatus = computed(() => view.value?.execution?.task_status || '');
      const queueBusy = computed(() => planning.value && ['queued', 'running', 'cancelling'].includes(queueStatus.value));
      async function cancelPlanningTask() {
        if (busy.value || !['queued','running'].includes(queueStatus.value)) return;
        busy.value = true;
        try {
          view.value = await request('/api/trips/' + selectedId.value + '/cancel', {
            method:'POST',body:JSON.stringify({task_id:view.value.execution.task_id})
          });
          notify(queueStatus.value==='cancelling' ? '取消请求已提交。' : '任务已取消。');
        } catch (e) { notify(e.message, 'error'); await refresh(); }
        finally { busy.value = false; }
      }
      const hasPlan = computed(() => !!(view.value && (view.value.draft || view.value.accepted_version || view.value.proposal)));
      const hasResults = computed(() => hasPlan.value || Object.values(view.value?.transport || {}).some(
        plan => plan && (plan.options?.length || plan.coverage?.length || plan.failures?.length)));
      const resultTabs = computed(() => hasPlan.value ? [
        {id:'itinerary',label:'每日行程'},{id:'map',label:'路线地图'},{id:'budget',label:'费用明细'},
        {id:'transport',label:'往返交通'},{id:'recommendations',label:'吃住推荐'}
      ] : [{id:'transport',label:'往返交通'}]);
      watch(() => [hasPlan.value, hasResults.value], () => {
        if (!hasPlan.value && hasResults.value) resultTab.value = 'transport';
      });
      const currentStatus = computed(() => {
        if (exporting.value) return '正在生成导出文件';
        if (queueStatus.value === 'queued') return '任务正在排队';
        if (queueStatus.value === 'cancelling') return '正在取消任务';
        if (planning.value || busy.value) {
          const event = events.value.filter(e => view.value && e.run_id === view.value.trip.last_run_id).at(-1);
          return event ? ({coordinator:'正在整理旅行条件', research:'正在查询旅行资料', transport:'正在比较往返交通', planner:'正在安排每日行程', validator:'正在核对时间和费用'})[event.agent] || '正在处理你的请求' : '正在处理你的请求';
        }
        if(view.value?.condition_updates?.count)return '条件已保存，等待应用到方案';
        return view.value ? stageLabel(view.value.trip.stage) : '从一个旅行想法开始';
      });
      const composerPlaceholder = computed(() => composerMode.value === 'guide' ? '粘贴攻略正文，保存到本次旅行…' : !selectedId.value ? '比如：两个人从北京去成都玩三天，想轻松一点，预算还没想好…' : pending.value && pending.value.type === 'clarification' ? '补充日期、人数或其他缺少的信息…' : hasPlan.value ? '比如：第二天改成室内活动，其他日期别动…' : '继续说说你的想法…');

      async function scrollConversation() {
        // 只在提交或加载新消息后定位，后台轮询不反复打断用户阅读。
        await nextTick();
        if (conversation.value) conversation.value.scrollTop = conversation.value.scrollHeight;
      }

      async function loadHistory(reset = false) {
        // 使用原有稳定序号分页；旅行切换后丢弃旧请求，当前确认卡始终取实时工作区。
        const id = selectedId.value;
        if (!id || historyLoading.value) return;
        if (reset) { historyRows.value = []; historyCursor = 0; }
        historyLoading.value = true;
        historyError.value = '';
        try {
          for (let page = 0; page < 20; page++) {
            const result = await request('/api/trips/' + id + '/history?after_seq=' + historyCursor + '&limit=200');
            if (id !== selectedId.value) return;
            const known = new Set(historyRows.value.map(row => row.id));
            historyRows.value.push(...result.items.filter(row => !known.has(row.id)));
            historyCursor = result.next_after_seq;
            historyMore.value = result.has_more;
            if (!result.has_more) break;
          }
        } catch (e) { historyError.value = '对话记录暂未加载成功，可以重试；当前方案仍可查看。'; }
        finally { historyLoading.value = false; }
      }

      function usePrompt(text) {
        // 快捷入口只帮助输入，不提交未读请求或自动确认。
        chatText.value = text;
        mobilePanel.value = 'chat';
        nextTick(() => document.getElementById('chat-input')?.focus());
      }

      function demoPrompt() {
        // 演示日期随当前日期变化；样例城市仅用于明确标记的离线体验。
        usePrompt('两人从哈尔滨去杭州玩三天，' + todayPlus(7) + '至' + todayPlus(9) + '，最早6:30出发，最晚22:00到站，喜欢自然景观，节奏轻松，预算还没想好，酒店还没订。');
      }

      function chooseAttachment(event) {
        const file = event.target.files && event.target.files[0];
        if (file) attachment.value = file;
        event.target.value = '';
      }

      function toggleSidebar() {
        // 宽屏折叠侧栏，窄屏以遮罩展开；不挤压对话和方案。
        if (window.matchMedia('(max-width: 900px)').matches) sidebarOpen.value = !sidebarOpen.value;
        else sidebarCollapsed.value = !sidebarCollapsed.value;
      }

      function submitText(text) {
        chatText.value = text;
        sendChat();
      }

      function openExport() {
        // 格式选择即导出操作，不额外要求接受；保存版本用于支持后续继续修改。
        exportError.value = '';
        exportOpen.value = true;
        drawerOpen.value = false;
      }

      async function savePlan() {
        if(busy.value || planning.value || !view.value)return;
        const target=view.value.proposal || view.value.draft || view.value.accepted_version;
        if(!target)return;
        busy.value=true;
        try{
          view.value=await request('/api/trips/'+selectedId.value+'/save',{method:'POST',body:JSON.stringify({target_id:target.id,base_version_id:view.value.accepted_version?.id || null})});
          await loadTrips();await refresh();
          if(!view.value.pending_action && view.value.accepted_version)notify('正式方案 v'+view.value.accepted_version.version_number+' 已保存，可随时重新打开或导出。');
          else notify('提交前复核发现信息变化，请查看新方案后再次确认。','warn');
        }catch(e){notify(e.message,'error');await refresh();}
        finally{busy.value=false;}
      }

      async function downloadExport(format) {
        if (exporting.value || !view.value) return;
        const target = view.value.proposal || view.value.draft || view.value.accepted_version;
        if (!target) return;
        exporting.value = true; busy.value = true; exportError.value = '';
        try {
          const response = await workspaceFetch('/api/trips/' + selectedId.value + '/export', {method:'POST',
            headers:{'Content-Type':'application/json'}, body:JSON.stringify({format, target_id:target.id})});
          if (!response.ok) {
            const error = await response.json();
            throw new Error(error.error?.message || '文件生成失败，请重试');
          }
          const blob = await response.blob();
          const url = URL.createObjectURL(blob), link = document.createElement('a');
          link.href = url;
          const name = response.headers.get('Content-Disposition')?.match(/filename\*=UTF-8''(.+)/)?.[1];
          link.download = name ? decodeURIComponent(name) : '旅行行程.' + format;
          document.body.appendChild(link); link.click(); link.remove();
          setTimeout(() => URL.revokeObjectURL(url), 60000);
          exportOpen.value = false;
          await refresh(); await loadTrips();
          notify('行程文件已生成，可在下载记录中查看。');
        } catch (e) { exportError.value = e.message; await refresh(); }
        finally { exporting.value = false; busy.value = false; await scrollConversation(); }
      }

      function rememberTrip(id) {
        // 地址只保存旅行 ID；刷新后通过原接口重新读取当前状态，不缓存或恢复旧确认。
        const hash = id ? '#trip=' + encodeURIComponent(id) : '';
        window.history.replaceState(null, '', window.location.pathname + window.location.search + hash);
      }

      async function sendChat() {
        // 一个入口分发到现有创建、消息、文档与评审接口，不在前端伪造业务成功。
        if (busy.value || queueBusy.value || (!chatText.value.trim() && !attachment.value)) return;
        const text = chatText.value.trim(), file = attachment.value;
        const exportCommand = text.match(/^(?:帮我|请)?导出(?:行程)?(?:为)?\s*(pdf|png|图片|长图)?[。！]?$/i);
        if (hasPlan.value && exportCommand && !file) {
          chatText.value = '';
          openExport();
          if (exportCommand[1]) await downloadExport(exportCommand[1].toLowerCase() === 'pdf' ? 'pdf' : 'png');
          return;
        }
        const guide = composerMode.value === 'guide';
        chatError.value = '';
        optimisticMessage.value = guide ? '添加一份攻略资料' : text;
        chatText.value = '';
        busy.value = true;
        await scrollConversation();
        try {
          if (!selectedId.value) {
            const data = await request('/api/trips', {method:'POST', body:JSON.stringify({
              message: guide || !text ? '我想规划旅行，并参考已有攻略。' : text, requirements:{}
            })});
            selectedId.value = data.trip.id;
            rememberTrip(data.trip.id);
            view.value = data;
            showCreate.value = false;
            historyRows.value = []; historyCursor = 0;
          } else if (text && !guide) {
            if (/^(?:帮我|请)?(?:看看|检查|评审).*(?:这份)?攻略[。！]?$/.test(text) && view.value.documents.length === 1) {
              review.value = await request('/api/trips/' + selectedId.value + '/documents/' + view.value.documents[0].id + '/review', {method:'POST'});
              navigate('guide');
            } else view.value = await request('/api/trips/' + selectedId.value + '/messages', {method:'POST', body:JSON.stringify({message:text})});
          }
          if (guide && text) await request('/api/trips/' + selectedId.value + '/documents', {method:'POST', body:JSON.stringify({title:'对话中添加的攻略', content:text, kind:'guide'})});
          if (file) {
            const fd = new FormData(); fd.append('file', file); fd.append('title', file.name.replace(/\.[^.]+$/, ''));
            await request('/api/trips/' + selectedId.value + '/documents/upload', {method:'POST', body:fd});
          }
          attachment.value = null;
          composerMode.value = 'message';
          await refresh();
          await loadTrips();
        } catch (e) {
          chatError.value = e.message;
          chatText.value = text;
          // 创建期间出错时，后端可能已经保存旅行；回读它，避免下次重试创建重复旅行。
          const id = e.payload?.error?.details?.trip_id;
          if (!selectedId.value && id) { selectedId.value = id; showCreate.value = false; }
          if (selectedId.value) { await refresh(); await loadHistory(); }
        } finally { optimisticMessage.value = ''; busy.value = false; await scrollConversation(); }
      }

      function composerKey(event) {
        // 输入法候选确认不发送；Shift+Enter 保留换行。
        if (event.key === 'Enter' && !event.shiftKey && !event.isComposing && event.keyCode !== 229) { event.preventDefault(); sendChat(); }
      }

      function sendDates() {
        const pieces = [];
        const start = quickDates.start || view.value?.requirements.start_date;
        const end = quickDates.end || view.value?.requirements.end_date;
        if (start) pieces.push('出发日期' + start);
        if (end) pieces.push('返程日期' + end);
        if (quickDates.earliest) pieces.push('最早' + quickDates.earliest + '出发');
        if (quickDates.latest) pieces.push('最晚' + quickDates.latest + '到站／落地');
        if (pieces.length) { chatText.value = pieces.join('，'); datesOpen.value = false; sendChat(); }
      }

      const emptyForm = () => ({
        origin_city: '',
        destination_city: '',
        start_date: '',
        end_date: '',
        earliest_time: '06:30',
        latest_time: '22:00',
        adults: 2,
        children: 0,
        budget: null,
        budget_mode: 'estimate',
        budget_scope: 'total',
        spending_style: 'standard',
        accommodation_rooms: null,
        interests: '自然景观',
        pace: 'relaxed',
        modes: 'flight,train',
        hotel_booked: false,
        hotel_name: '',
        hotel_address: '',
        hotel_price: null,
        hotel_nightly: null,
        message: ''
      });

      const form = reactive(emptyForm());

      const reqForm = reactive({
        origin_city: '', destination_city: '', start_date: '', end_date: '',
        earliest_time: '', latest_time: '', adults: 2, children: 0,
        budget: null, budget_mode: 'estimate', budget_scope: 'total', spending_style: 'standard', accommodation_rooms: null, interests: '',
        hotel_name: '', hotel_address: '', hotel_total: null, hotel_booked: false
      });

      const docForm = reactive({ title: '', content: '', published_at: '' });
      const memoryForm = reactive({ key: 'pace', value: '轻松节奏' });

      const navigation = [
        {id:'itinerary', icon:'⌁', label:'行程总览', kicker:'THE ITINERARY', description:'每天的安排，都有时间与预算依据'},
        {id:'transport', icon:'⇄', label:'往返交通', kicker:'GETTING THERE', description:'比较费用、班次全程耗时与换乘负担'},
        {id:'guide', icon:'▤', label:'攻略与资料', kicker:'YOUR REFERENCES', description:'带上已有攻略，检查是否适合这次旅行'},
        {id:'evidence', icon:'◇', label:'证据与来源', kicker:'BEHIND EVERY CHOICE', description:'区分工具结果、演示数据与待核实信息'},
        {id:'events', icon:'◎', label:'协作记录', kicker:'AGENTS AT WORK', description:'查看实际执行事件、调用与核验结论'},
        {id:'memory', icon:'♡', label:'旅行偏好', kicker:'MADE FOR YOU', description:'经你同意，再把偏好带到下一次旅行'}
      ];
      const activeSection = computed(() => navigation.find(n => n.id === activeTab.value) || navigation[0]);
      const modeText = computed(() => !health.value ? '服务连接中' : (health.value.offline_demo || view.value?.trip.offline_mode) ? '离线演示样例' : health.value.status === 'ok' ? '真实数据模式' : '服务待配置');
      const workflowSteps = ['对齐需求', '查询与规划', '核验与确认', '出发与调整'];
      const workflowIndex = computed(() => !view.value ? 0 : view.value.accepted_version ? 3 : view.value.draft ? 2 : view.value.trip.requirements_confirmed ? 1 : 0);
      const tripDayCount = computed(() => {
        const req = view.value && view.value.requirements;
        if (!req || !req.start_date || !req.end_date) return 0;
        return Math.round((new Date(req.end_date) - new Date(req.start_date)) / 86400000) + 1;
      });
      const workspaceHeadline = computed(() => pending.value && pending.value.type === 'proposal_confirmation' ? '只改想改的，保留已确定的。' : displayVersion.value ? (view.value.requirements.destination_city ? '你的' + view.value.requirements.destination_city + '之旅，已经有了轮廓。' : '你的旅程，已经有了轮廓。') : '先把这次旅行，安排明白。');
      const workspaceDescription = computed(() => pending.value && pending.value.type === 'proposal_confirmation' ? '查看下方变更提案；确认前，正式行程保持原版本。' : displayVersion.value ? '检查每日安排、交通与核验提醒，再决定下一步。' : '确认时间边界、预算与已订安排，让规划从真实约束出发。');
      const agentCards = computed(() => [
        {id:'coordinator', label:'需求协调', glyph:'协'}, {id:'research', label:'资料检索', glyph:'资'},
        {id:'transport', label:'交通比较', glyph:'交'}, {id:'planner', label:'行程规划', glyph:'规'}, {id:'validator', label:'约束核验', glyph:'核'}
      ].map(agent => {
        const runId = view.value && view.value.trip.last_run_id;
        const relevant = events.value.filter(e => e.agent === agent.id && (!runId || e.run_id === runId));
        const event = relevant[relevant.length - 1];
        const state = !event ? '尚未执行' : event.status === 'waiting' && !view.value.pending_action ? '已处理确认' : ({failed:'执行失败', waiting:'等待确认', warning:'有提醒', running:'处理中'})[event.status] || '已有执行记录';
        return {...agent, state, summary: event ? event.summary : '尚无该角色的执行记录'};
      }));
      function navigate(tab) {
        if (!selectedId.value || showCreate.value) {
          if (trips.value.length) { selectTrip(trips.value[0].id).then(() => { activeTab.value = tab; }); }
          else { createIntent.value = tab; notify(tab === 'guide' ? '先建立本次旅行，攻略才能按你的日期和预算进行评审。' : '先创建一次旅行，相关结果会随规划生成。'); }
          return;
        }
        if (['itinerary', 'transport', 'budget'].includes(tab)) { resultTab.value = tab; mobilePanel.value = 'plan'; showPlan.value = true; drawerOpen.value = false; }
        else { activeTab.value = tab; drawerOpen.value = true; }
        focusedEvidence.value = [];
        if (tab === 'events') loadEvents();
      }
      function prepareGuide() { createIntent.value = 'guide'; notify('填写本次出发条件并创建旅行后，即可导入攻略进行评审。'); }
      function openEvidence(ids) { navigate('evidence'); focusedEvidence.value = ids; evidenceFilter.value = 'all'; }

      const pending = computed(() => view.value ? view.value.pending_action : null);
      const pendingQuestions = computed(() => {
        if (!view.value || !view.value.pending_action) return [];
        const data = view.value.pending_action.data || {};
        return data.questions || [];
      });
      const configIssues = computed(() => {
        if (view.value && view.value.config && view.value.config.issues) return view.value.config.issues;
        if (health.value && health.value.issues) return health.value.issues;
        return [];
      });
      const conditionUpdates = computed(() => view.value?.condition_updates || {changes:[],instructions:[],count:0,can_undo:false});
      const conditionVersions = computed(() => view.value?.condition_versions || {});
      function conditionSummary(req) {
        if (!req) return '暂无快照';
        return [(req.origin_city || '待定') + ' → ' + (req.destination_city || '待定'),
          (req.start_date || '待定') + ' 至 ' + (req.end_date || '待定'),
          (req.travelers?.adults || 0) + '位成人 / ' + (req.travelers?.children || 0) + '位儿童',
          req.budget_mode === 'estimate' ? '先估算费用' : money(req.budget) + (req.budget_scope === 'per_person' ? '/人' : '/全组'),
          paceLabel(req.pace), (req.interests || []).join('、'),
          (req.allowed_modes || []).map(modeLabel).join('/'),
          req.hotel?.name || '住宿待定', req.home_location?.address || req.home_location?.name || '时间条件按班次出发／到达计算'
        ].filter(Boolean).join(' · ');
      }
      function transportAudit(plan) {
        const a = plan?.audit || {};
        if (!Object.keys(a).length) return '尚无查询统计';
        const groups = {price:0, time:0, sold:0, transfer:0, other:0};
        for (const [code, count] of Object.entries(a.excluded_by || {})) {
          const group = code === 'price_unavailable' ? 'price' : code === 'sold_out' ? 'sold' :
            /connection|transfer/.test(code) ? 'transfer' : /time|depart|arrive|hotel|return/.test(code) ? 'time' : 'other';
          groups[group] += Number(count) || 0;
        }
        return `原始记录 ${a.records ?? '—'} · 进入计算 ${a.calculation_pool ?? '—'} · 展示 ${a.displayed ?? '—'}；排除：票价缺失 ${groups.price} / 时间不可行 ${groups.time} / 售罄或余票不足 ${groups.sold} / 换乘限制 ${groups.transfer} / 其他 ${groups.other}`;
      }
      // 按依赖说明本次更新会重算哪一部分；交通条件未变时后端会复用已有班次。
      const recalcLabels = computed(() => {
        const scope = view.value?.recalc_scope || {};
        const labels = [];
        labels.push(scope.transport ? '重新查询往返交通' : '沿用当前往返班次');
        for (const name of scope.research || []) {
          labels.push({pois: '重新查询景点资料', restaurants: '更新餐厅候选', hotels: '更新住宿候选',
            weather: '更新天气', routes: '重算市内路线'}[name] || name);
        }
        if (scope.budget) labels.push('重新核算费用');
        if (scope.itinerary) labels.push('检查日程与硬条件');
        return labels;
      });
      const conditionFields = computed(() => {
        const req=view.value?.requirements;
        if(!req)return [];
        return [
          {key:'destination_city',label:'路线',text:(req.origin_city||'出发地待定')+' → '+((req.destination_landmarks||[]).join('、')||req.destination_city||req.destination_region||'目的地待定')},
          {key:'start_date',label:'日期',text:(req.start_date||'待定')+' 至 '+(req.end_date||'待定')},
          {key:'travelers',label:'同行',text:req.travelers.adults+'位成人'+(req.travelers.children?' · '+req.travelers.children+'位儿童':'')},
          {key:'budget',label:'预算',text:req.budget_mode==='estimate'?'先估算费用':money(req.budget)+(req.budget_scope==='per_person'?' / 人':' / 全员')},
          {key:'allowed_modes',label:'往返',text:(req.allowed_modes||[]).map(modeLabel).join(' / ')},
          {key:'earliest_departure',label:'出行时间',text:'最早'+timeOf(req.earliest_departure)+'出发 · 最晚'+timeOf(req.latest_return)+'到站／落地'},
          {key:'pace',label:'节奏',text:paceLabel(req.pace)},
          {key:'interests',label:'兴趣',text:(req.interests||[]).join('、')||'待补充'},
          {key:'local_transport_preference',label:'市内交通',text:({balanced:'综合比较',public:'公共交通优先',taxi:'打车优先',walk:'步行优先'})[req.local_transport_preference]},
          {key:'hotel',label:'住宿',text:req.hotel.booked?req.hotel.name+'（已订）':({economy:'经济',standard:'适中',comfort:'舒适'})[req.spending_style]+' · 待推荐'}
        ].map(f=>({...f,changed:conditionUpdates.value.changes.some(c=>c.field===f.key||(f.key==='hotel'&&c.field==='spending_style')||(f.key==='start_date'&&['end_date','duration_days'].includes(c.field))||(f.key==='earliest_departure'&&c.field==='latest_return')||(f.key==='budget'&&['budget_mode','budget_scope'].includes(c.field))||(f.key==='destination_city'&&c.field.startsWith('destination_')))}));
      });
      const canEditRequirements = computed(() => !!view.value);
      async function conditionAction(action) {
        if(busy.value || queueBusy.value || (action==='plan' && planning.value))return;
        busy.value=true;exportOpen.value=false;
        try {
          const path=action==='plan'?'plan':'conditions/'+action;
          view.value=await request('/api/trips/'+selectedId.value+'/'+path,{method:'POST'});
          await refresh();await loadTrips();
        }catch(e){notify(e.message,'error');}
        finally{busy.value=false;await scrollConversation();}
      }
      const displayVersion = computed(() => {
        if (!view.value) return null;
        if (view.value.draft && !view.value.proposal) return view.value.draft;
        if (view.value.accepted_version) {
          const base=view.value.accepted_version,proposal=view.value.proposal;
          if(!proposal)return base;
          const changed=new Map(proposal.days.map(d=>[d.day_index,d]));
          return {...base,days:base.days.map(d=>changed.get(d.day_index)||d),budget:proposal.budget,summary:proposal.summary};
        }
        return null;
      });
      const coverPhoto = computed(() => {
        const photo = photoAssets.value.cover;
        return photo && !photoFailures.value[photo.id] ? photo : null;
      });
      function photoFor(id) {
        const photo = photoAssets.value[id];
        return photo && !photoFailures.value[photo.id] ? photo : null;
      }
      function photoFailed(id) { photoFailures.value[id] = true; }
      async function openPhoto(photo) {
        largePhotoFailed.value = false;
        selectedPhoto.value = photo;
        await nextTick();
        photoDialog.value?.focus();
      }
      // 行程先展示；仅查询当前日期的景点，切换旅行/版本后丢弃旧异步结果。
      watch(() => [selectedId.value, view.value?.proposal?.id || displayVersion.value?.id || '', selectedDay.value].join('|'), () => {
        const trip = selectedId.value, version = view.value?.proposal?.id || displayVersion.value?.id;
        const context = trip + '|' + version;
        if (context !== photoContext) {
          photoContext = context; photoGeneration++;
          photoAssets.value = {}; photoPending.value = {}; photoFailures.value = {}; selectedPhoto.value = null;
        }
        if (!trip || !version) return;
        const generation = photoGeneration;
        const days = view.value.proposal?.days || displayVersion.value.days.filter(day => day.day_index === selectedDay.value);
        const items = days.flatMap(day => day.items).filter(item => item.type === 'sight');
        const targets = [{key:'cover', suffix:''}, ...items.map(item => ({key:item.id, suffix:'?item_id=' + encodeURIComponent(item.id)}))];
        for (const target of targets) {
          if (target.key in photoAssets.value || photoPending.value[target.key]) continue;
          photoPending.value[target.key] = true;
          request('/api/trips/' + trip + '/photos' + target.suffix).then(result => {
            if (generation === photoGeneration) photoAssets.value[target.key] = result.photo || null;
          }).catch(() => {
            if (generation === photoGeneration) photoAssets.value[target.key] = null;
          }).finally(() => {
            if (generation === photoGeneration) photoPending.value[target.key] = false;
          });
        }
      });
      const displayVersionTitle = computed(() => {
        if (!view.value) return '行程';
        if (pending.value && pending.value.type === 'plan_confirmation') return '行程方案';
        return '旅行行程 v' + (view.value.accepted_version ? view.value.accepted_version.version_number : '');
      });
      const itineraryDays=computed(()=>{
        const days=displayVersion.value?.days||[];
        const replacement=new Map((view.value?.proposal?.days||[]).map(d=>[d.day_index,d]));
        return days.map(d=>replacement.get(d.day_index)||d);
      });
      const selectedItineraryDay=computed(()=>itineraryDays.value.find(d=>d.day_index===selectedDay.value));
      const routePlaces=computed(()=>(selectedItineraryDay.value?.items||[]).filter(item=>item.location?.lat!=null&&item.location?.lon!=null&&!['transport','transfer'].includes(item.type)));
      const selectedRoutePlace=computed(()=>routePlaces.value.find(item=>item.id===selectedItemId.value));
      watch(()=>[selectedId.value,selectedDay.value,view.value?.proposal?.id||displayVersion.value?.id].join('|'),()=>{selectedItemId.value='';});
      watch(itineraryDays,days=>{
        if(days.length&&!days.some(day=>day.day_index===selectedDay.value))selectedDay.value=days[0].day_index;
      });
      async function focusItineraryItem(id,fromMap=false){
        selectedItemId.value=id;
        if(fromMap){
          resultTab.value='itinerary';mobilePanel.value='plan';showPlan.value=true;
          await nextTick();
          const item=Array.from(resultScroll.value?.querySelectorAll('[data-item-id]')||[]).find(node=>node.dataset.itemId===id);
          item?.scrollIntoView({block:'center',behavior:'instant'});
        }
      }
      function toggleRoutePanel(){routePanelOpen.value=!routePanelOpen.value;}
      const editorMapItems=computed(()=>editorItems.value.map(i=>({...i,start:i.date+'T'+i.startTime,end:i.date+'T'+i.endTime})).sort((a,b)=>a.start.localeCompare(b.start)));
      const editorDayTotal=computed(()=>editorItems.value.reduce((sum,i)=>sum+Number(i.cost||0),0));
      function editableItem(item){return !item.locked&&['sight','meal','rest'].includes(item.type);}
      async function openDayEditor(){
        const day=selectedItineraryDay.value;if(!day)return;
        editorDayIndex=day.day_index;editorTarget=(view.value.proposal||view.value.draft||view.value.accepted_version).id;
        editorItems.value=day.items.filter(i=>!(i.type==='transfer'&&!i.locked&&i.location?.lat!=null&&(i.cost_note?.includes('市内')||i.title.startsWith('打车前往')||i.title.startsWith('步行前往')))).map(i=>({...JSON.parse(JSON.stringify(i)),date:day.date,startTime:timeOf(i.start),endTime:timeOf(i.end)}));
        editorError.value='';newPoi.value='';editorOpen.value=true;
        try{poiCandidates.value=await request('/api/trips/'+selectedId.value+'/poi-candidates');}catch(e){editorError.value=e.message;}
      }
      function addEditorPoi(){
        const poi=poiCandidates.value.find(p=>p.evidence_id===newPoi.value);if(!poi)return;
        const day=selectedItineraryDay.value;
        const [h,m]=timeOf(day.window_start).split(':').map(Number),endMinutes=Math.min(h*60+m+60,1439);
        editorItems.value.push({id:null,poi_evidence_id:poi.evidence_id,type:'sight',title:poi.name,date:day.date,startTime:timeOf(day.window_start),endTime:String(Math.floor(endMinutes/60)).padStart(2,'0')+':'+String(endMinutes%60).padStart(2,'0'),
          location:poi.location,cost:Number(poi.ticket_price||0)*view.value.requirements.travelers.adults,locked:false});
        newPoi.value='';
      }
      async function saveDayEditor(){
        editorSaving.value=true;editorError.value='';
        try{
          const items=editorItems.value.map(i=>({id:i.id||null,poi_evidence_id:i.poi_evidence_id||null,start:editableItem(i)?i.date+'T'+i.startTime+':00':i.start,end:editableItem(i)?i.date+'T'+i.endTime+':00':i.end,title:i.title,cost:Number(i.cost||0)}));
          view.value=await request('/api/trips/'+selectedId.value+'/days',{method:'PUT',body:JSON.stringify({target_id:editorTarget,day_index:editorDayIndex,items})});
          editorOpen.value=false;await loadHistory();notify('行程、地图和费用已更新，可继续调整或导出。');
        }catch(e){editorError.value=e.message;}finally{editorSaving.value=false;}
      }
      const activeIssues = computed(() => {
        if (!view.value) return [];
        if (pending.value && pending.value.type === 'plan_confirmation' && view.value.draft) return view.value.draft.issues || [];
        if (view.value.accepted_version) return view.value.accepted_version.issues || [];
        return [];
      });
      const outboundPlan = computed(() => view.value && view.value.transport ? view.value.transport.outbound : null);
      const returnPlan = computed(() => view.value && view.value.transport ? view.value.transport['return'] : null);
      const offlineTransport = computed(() => !!(outboundPlan.value && outboundPlan.value.fixture));
      const filteredEvidence = computed(() => {
        if (!view.value) return [];
        const all = view.value.evidence || [];
        const list = focusedEvidence.value.length ? all.filter(e => focusedEvidence.value.includes(e.id)) : all;
        if (evidenceFilter.value === 'all') return list;
        if (evidenceFilter.value === 'ok' || evidenceFilter.value === 'failed') return list.filter(function(e){ return e.status === evidenceFilter.value; });
        return list.filter(function(e){ return e.kind === evidenceFilter.value; });
      });
      const diffCost = computed(() => {
        if (!view.value || !view.value.proposal) return 0;
        return view.value.proposal.diff.cost_delta || 0;
      });
      const runMode = computed(() => {
        if (!view.value || !view.value.run) return '—';
        return view.value.run.mode === 'offline_demo' ? '离线规则' : 'LLM';
      });
      const proposalScopeText = computed(() => {
        if (!view.value || !view.value.proposal) return '';
        return (view.value.proposal.scope_day_indexes || []).map(function(i){ return i + 1; }).join('、');
      });

      function notify(message, type) {
        notice.value = message;
        noticeType.value = type || '';
        setTimeout(function(){ notice.value = ''; }, 5000);
      }

      async function request(path, options) {
        const opts = options || {};
        const headers = opts.body instanceof FormData ? {} : { 'Content-Type': 'application/json' };
        const res = await workspaceFetch(path, Object.assign({}, opts, { headers: Object.assign(headers, opts.headers || {}) }));
        let data = null;
        try { data = await res.json(); } catch (e) { data = null; }
        if (!res.ok) {
          if(res.status===401&&authRequired.value){authUser.value=null;trips.value=[];view.value=null;selectedId.value='';}
          const msg = data?.error?.message || data?.detail || ('HTTP ' + res.status);
          const err = new Error(msg);
          err.payload = data;
          throw err;
        }
        return data;
      }

      async function loadHealth() {
        try { health.value = await request('/api/health'); } catch (e) { /* 忽略 */ }
      }

      async function loadTrips() {
        try {
          trips.value = await request('/api/trips');
          if(authRequired.value&&authUser.value)await loadCollaboration();
          if (!showCreate.value && !selectedId.value && trips.value.length) {
            selectedId.value = trips.value[0].id;
            await refresh();
          }
        } catch (e) { notify(e.message, 'error'); }
      }

      async function refresh() {
        if (!selectedId.value) return;
        const id=selectedId.value;
        try {
          const data = await request('/api/trips/' + id);
          if(selectedId.value!==id)return;
          view.value = data;
          if (!showReqEdit.value) fillReqForm(data.requirements);
          await loadEvents();
          await loadHistory();
          await loadTripCollaboration();
        } catch (e) { notify(e.message, 'error'); }
      }

      async function selectTrip(id) {
        if (busy.value) return;
        selectedDay.value = 0;
        showCreate.value = false;
        activeTab.value = 'itinerary';
        focusedEvidence.value = [];
        showReqEdit.value = false;
        selectedId.value = id || '';
        collabError.value='';proposalDays.value=[];proposalNote.value='';
        collabMembers.value=[];collabProposals.value=[];
        if(isSharedTrip.value)showPlan.value=true;
        rememberTrip(id);
        view.value = null;
        review.value = null;
        events.value = [];
        chatText.value = ''; chatError.value = ''; historyRows.value = []; historyCursor = 0;
        resultTab.value = 'itinerary'; drawerOpen.value = false; sidebarOpen.value = false;
        if (id) await refresh();
        await scrollConversation();
      }

      function startNew() {
        if (busy.value) return;
        Object.assign(form, emptyForm());
        chatText.value = ''; chatError.value = ''; historyRows.value = []; historyCursor = 0;
        optimisticMessage.value = ''; attachment.value = null; composerMode.value = 'message';
        drawerOpen.value = false; sidebarOpen.value = false; mobilePanel.value = 'chat'; review.value = null;
        exportOpen.value = false; exportError.value = '';
        detailsOpen.value = false;
        activeTab.value = 'itinerary';
        events.value = [];
        focusedEvidence.value = [];
        createIntent.value = 'itinerary';
        showCreate.value = true;
        selectedId.value = '';
        view.value = null;
        rememberTrip('');
      }

      function fillDemo() {
        form.origin_city = '哈尔滨';
        form.destination_city = '杭州';
        form.start_date = todayPlus(7);
        form.end_date = todayPlus(9);
        form.earliest_time = '06:30';
        form.latest_time = '22:00';
        form.adults = 2;
        form.children = 0;
        form.budget = 6500;
        form.budget_mode = 'known';
        detailsOpen.value = true;
        form.budget_scope = 'total';
        form.interests = '自然景观';
        form.pace = 'relaxed';
        form.hotel_booked = true;
        form.hotel_name = '杭州西湖国宾馆';
        form.hotel_address = '西湖边';
        form.hotel_price = 1800;
        form.message = '两人从哈尔滨去杭州玩三天，喜欢自然景观，节奏轻松，酒店已经订好。';
        showCreate.value = true;
      }

      function buildRequirementsPayload() {
        return {
          origin_city: form.origin_city,
          destination_city: form.destination_city,
          start_date: form.start_date || null,
          end_date: form.end_date || null,
          earliest_departure: form.earliest_time || null,
          latest_return: form.latest_time || null,
          travelers: { adults: Number(form.adults || 1), children: Number(form.children || 0) },
          budget: form.budget_mode === 'known' ? (form.budget || null) : null,
          budget_mode: form.budget_mode,
          budget_scope: form.budget_scope,
          spending_style: form.spending_style,
          accommodation_rooms: form.accommodation_rooms || null,
          interests: String(form.interests || '').split(/[,，、\s]+/).filter(Boolean),
          pace: form.pace,
          allowed_modes: String(form.modes || 'flight,train').split(/[,，\s]+/).filter(Boolean),
          hubs: [],
          hotel: {
            booked: !!form.hotel_booked,
            name: form.hotel_name || '',
            address: form.hotel_address || '',
            total_price: form.hotel_price || null,
            price_per_night: form.hotel_nightly || null
          }
        };
      }

      async function createTrip() {
        if (busy.value) return;
        busy.value = true;
        try {
          const data = await request('/api/trips', {
            method: 'POST',
            body: JSON.stringify({ message: form.message || '', requirements: buildRequirementsPayload() })
          });
          selectedId.value = data.trip.id;
          view.value = data;
          showCreate.value = false;
          activeTab.value = createIntent.value;
          await loadEvents();
          fillReqForm(data.requirements);
          await loadTrips();
          notify('旅行已创建，请确认结构化需求。');
        } catch (e) {
          notify(e.message, 'error');
        } finally { busy.value = false; }
      }

      function fillReqForm(req) {
        if (!req) return;
        reqForm.origin_city = req.origin_city || '';
        reqForm.destination_city = req.destination_city || '';
        reqForm.start_date = req.start_date || '';
        reqForm.end_date = req.end_date || '';
        reqForm.earliest_time = req.earliest_departure ? String(req.earliest_departure).slice(11, 16) : '';
        reqForm.latest_time = req.latest_return ? String(req.latest_return).slice(11, 16) : '';
        reqForm.adults = req.travelers ? req.travelers.adults : 1;
        reqForm.children = req.travelers ? req.travelers.children : 0;
        reqForm.budget = req.budget;
        reqForm.budget_mode = req.budget_mode || (req.budget ? 'known' : 'estimate');
        reqForm.budget_scope = req.budget_scope || 'total';
        reqForm.spending_style = req.spending_style || 'standard';
        reqForm.local_transport_preference = req.local_transport_preference || 'balanced';
        reqForm.max_transfers = req.max_transfers == null ? '' : req.max_transfers;
        reqForm.accommodation_rooms = req.accommodation_rooms || null;
        reqForm.interests = (req.interests || []).join('、');
        reqForm.hotel_booked = !!(req.hotel && req.hotel.booked);
        reqForm.hotel_name = req.hotel ? req.hotel.name : '';
        reqForm.hotel_address = req.hotel ? req.hotel.address : '';
        reqForm.hotel_total = req.hotel ? req.hotel.total_price : null;
      }

      function toggleReqEdit() {
        showReqEdit.value = true;
        if (view.value) { fillReqForm(view.value.requirements); activeTab.value = 'requirements'; drawerOpen.value = true; }
      }

      function requirementPatch() {
        const patch = {
          origin_city: reqForm.origin_city,
          destination_city: reqForm.destination_city,
          travelers: { adults: Number(reqForm.adults || 1), children: Number(reqForm.children || 0) },
          budget_mode: reqForm.budget_mode,
          budget_scope: reqForm.budget_scope,
          spending_style: reqForm.spending_style,
          local_transport_preference: reqForm.local_transport_preference,
          max_transfers: reqForm.max_transfers === '' || reqForm.max_transfers == null ? null : Number(reqForm.max_transfers),
          interests: String(reqForm.interests || '').split(/[,，、\s]+/).filter(Boolean),
          hotel: {
            booked: reqForm.hotel_booked,
            name: reqForm.hotel_name || '',
            address: reqForm.hotel_address || '',
            total_price: reqForm.hotel_total || null
          }
        };
        if (reqForm.budget_mode === 'known') patch.budget = reqForm.budget || 0;
        if (reqForm.accommodation_rooms) patch.accommodation_rooms = reqForm.accommodation_rooms;
        if (reqForm.start_date) patch.start_date = reqForm.start_date;
        if (reqForm.end_date) patch.end_date = reqForm.end_date;
        if (reqForm.earliest_time) patch.earliest_departure = reqForm.start_date ? (reqForm.start_date + 'T' + reqForm.earliest_time) : reqForm.earliest_time;
        if (reqForm.latest_time) patch.latest_return = reqForm.end_date ? (reqForm.end_date + 'T' + reqForm.latest_time) : reqForm.latest_time;
        const current=view.value.requirements;
        return Object.fromEntries(Object.entries(patch).filter(([key,value])=>JSON.stringify(value)!==JSON.stringify(current[key])));
      }

      async function saveRequirements() {
        busy.value = true;
        try {
          const patch = requirementPatch();
          view.value = await request('/api/trips/' + selectedId.value + '/requirements', {
            method: 'PATCH', body: JSON.stringify({ requirements: patch, continue_run: false })
          });
          showReqEdit.value = false;
          drawerOpen.value = false;
          notify('需求已更新。');
          await refresh();
        } catch (e) { notify(e.message, 'error'); }
        finally { busy.value = false; await scrollConversation(); }
      }

      async function sendAnswer() {
        if (!answer.value.trim()) return;
        busy.value = true;
        try {
          const data = await request('/api/trips/' + selectedId.value + '/messages', {
            method: 'POST', body: JSON.stringify({ message: answer.value })
          });
          view.value = data;
          answer.value = '';
          await refresh();
        } catch (e) { notify(e.message, 'error'); }
        finally { busy.value = false; }
      }

      async function respond(action) {
        if (busy.value) return;
        if(['accept','confirm'].includes(action)&&['plan_confirmation','proposal_confirmation'].includes(pending.value?.type))return savePlan();
        busy.value = true;
        try {
          const data = await request('/api/trips/' + selectedId.value + '/respond', {
            method: 'POST', body: JSON.stringify({ action: action })
          });
          view.value = data;
          notify(action === 'accept' || action === 'confirm' ? '已提交确认。' : '已取消。');
          await loadTrips();
          await loadEvents();
          await loadHistory();
          await scrollConversation();
        } catch (e) { notify(e.message, 'error'); }
        finally { busy.value = false; await scrollConversation(); }
      }

      async function sendRevision() {
        if (busy.value) return;
        if (!revisionText.value.trim()) return;
        busy.value = true;
        try {
          const data = await request('/api/trips/' + selectedId.value + '/messages', {
            method: 'POST', body: JSON.stringify({ message: revisionText.value })
          });
          view.value = data;
          activeTab.value = 'itinerary';
          revisionText.value = '';
          notify(data.execution?.running ? '修改请求已提交，完成后可查看差异。' : '修改请求已处理。');
        } catch (e) { notify(e.message, 'error'); }
        finally { busy.value = false; }
      }

      async function sendMessage(text) {
        busy.value = true;
        try {
          const data = await request('/api/trips/' + selectedId.value + '/messages', {
            method: 'POST', body: JSON.stringify({ message: text })
          });
          view.value = data;
          notify('已提交。');
        } catch (e) { notify(e.message, 'error'); }
        finally { busy.value = false; }
      }

      async function loadEvents() {
        if (!selectedId.value) return;
        try { events.value = await request('/api/trips/' + selectedId.value + '/events'); } catch (e) { /* 忽略 */ }
        if (activeTab.value==='events' && traceTaskId.value) await loadTaskTrace();
      }

      async function addDocument() {
        if (!docForm.content.trim()) return;
        busy.value = true;
        try {
          await request('/api/trips/' + selectedId.value + '/documents', {
            method: 'POST',
            body: JSON.stringify({ title: docForm.title, content: docForm.content, published_at: docForm.published_at || null, kind: 'guide' })
          });
          await refresh();
          notify('资料已保存到本次旅行资料库。');
        } catch (e) { notify(e.message, 'error'); }
        finally { busy.value = false; }
      }

      async function uploadDocument(event) {
        const file = event.target.files && event.target.files[0];
        if (!file) return;
        const fd = new FormData();
        fd.append('file', file);
        fd.append('title', file.name.replace(/\.[^.]+$/, ''));
        busy.value = true;
        try {
          await request('/api/trips/' + selectedId.value + '/documents/upload', { method: 'POST', body: fd });
          await refresh();
          notify('文件已上传并分块。');
        } catch (e) { notify(e.message, 'error'); }
        finally { busy.value = false; event.target.value = ''; }
      }

      async function loadDemoGuide() {
        try {
          const data = await request('/api/demo/guide');
          docForm.title = data.title;
          docForm.content = data.content;
          docForm.published_at = '2025-04-12';
        } catch (e) { notify(e.message, 'error'); }
      }

      async function reviewDocument(id) {
        busy.value = true;
        try {
          review.value = await request('/api/trips/' + selectedId.value + '/documents/' + id + '/review', { method: 'POST' });
          navigate('guide');
          await loadHistory();
        } catch (e) { notify(e.message, 'error'); }
        finally { busy.value = false; }
      }

      async function confirmMemory(id) {
        try { await request('/api/memory/' + id + '/confirm', { method: 'POST' }); await refresh(); notify('偏好已记住。'); }
        catch (e) { notify(e.message, 'error'); }
      }
      async function rejectMemory(id) {
        try { await request('/api/memory/' + id + '/reject', { method: 'POST' }); await refresh(); notify('已拒绝该偏好。'); }
        catch (e) { notify(e.message, 'error'); }
      }
      async function deleteMemory(memory) {
        // 带上界面读取时的版本，防止删除用户在其他窗口刚刚修改的偏好。
        try { await request('/api/memory/' + memory.id + '?expected_version=' + memory.version, { method: 'DELETE' }); await refresh(); notify('偏好已删除。'); }
        catch (e) { notify(e.message, 'error'); }
      }
      async function editMemory(memory) {
        const value = window.prompt('修改偏好：' + labelOfKey(memory.key), memory.value);
        if (!value || value === memory.value) return;
        try {
          // 版本校验由后端事务完成；冲突时提示刷新，不静默覆盖新内容。
          await request('/api/memory/' + memory.id, { method: 'PATCH', body: JSON.stringify({ value: value, expected_version: memory.version }) });
          await refresh(); notify('偏好已更新。');
        } catch (e) { notify(e.message, 'error'); }
      }
      async function saveMemory() {
        if (!memoryForm.key.trim() || !memoryForm.value.trim()) return;
        try {
          // 用户主动点击“记住”即为明确保存；模型建议仍走待确认入口。
          await request('/api/memory', { method: 'POST', body: JSON.stringify({ key: memoryForm.key, value: memoryForm.value, source_text: '用户手动填写', trip_id: selectedId.value || null }) });
          await refresh(); notify('偏好已记住。');
        } catch (e) { notify(e.message, 'error'); }
      }

      function diffCount(kind) {
        if (!view.value || !view.value.proposal) return 0;
        const days = view.value.proposal.diff.days || [];
        let n = 0;
        days.forEach(function(day){ (day.items || []).forEach(function(item){ if (item.kind === kind) n += 1; }); });
        return n;
      }
      function conflictReasons() {
        if (!pending.value) return [];
        const data = pending.value.data || {};
        if (data.failures) return data.failures.map(function(f){ return (f.direction ? f.direction + '：' : '') + (f.message || f.code); });
        if (data.issues) return data.issues.map(function(i){ return i.message; });
        if (data.reasons) return data.reasons;
        if (pending.value.message) return [pending.value.message];
        return [];
      }
      function money(value) {
        if (value === null || value === undefined || value === '') return '—';
        const n = Number(value);
        if (Number.isNaN(n)) return '—';
        return '¥' + n.toLocaleString('zh-CN', { maximumFractionDigits: 0 });
      }
      function timeOf(value) { return value ? String(value).slice(11, 16) : ''; }
      function dateTime(value) { return value ? String(value).replace('T', ' ').slice(0, 16) : ''; }
      function intercityMinutes(option) {
        if (option.intercity_minutes != null) return option.intercity_minutes;
        const segments = option.segments || [];
        if (!segments.length) return 0;
        const duration = new Date(segments[segments.length - 1].arrive) - new Date(segments[0].depart);
        return Number.isFinite(duration) ? Math.max(0, Math.round(duration / 60000)) : 0;
      }

      function minutesText(minutes) {
        if (minutes === null || minutes === undefined) return '—';
        const h = Math.floor(minutes / 60);
        const m = minutes % 60;
        return h ? (h + ' 小时 ' + m + ' 分钟') : (m + ' 分钟');
      }
      function stageLabel(stage) { return STAGE_LABELS[stage] || stage; }
      function stageBadge(stage) {
        if (stage === 'accepted') return 'ok';
        if (stage === 'failed' || stage === 'cancelled') return 'danger';
        if (stage === 'awaiting_plan_confirmation' || stage === 'awaiting_proposal_confirmation') return 'warn';
        return 'info';
      }
      function paceLabel(pace) { return PACES[pace] || pace; }
      function typeLabel(type) { return TYPE_LABELS[type] || type; }
      function factLabel(fact) { return FACT_LABELS[fact] || fact; }
      function itemIcon(type) { return ITEM_ICONS[type] || '•'; }
      function modeLabel(mode) { return mode === 'flight' ? '航班' : mode === 'train' ? '铁路' : mode; }
      function optionTitle(opt) {
        if (!opt || !opt.segments || !opt.segments.length) return '方案';
        const first = opt.segments[0];
        const last = opt.segments[opt.segments.length - 1];
        return (opt.origin_connector?.requested_city || first.from_city) + ' → ' + (opt.destination_connector?.requested_city || last.to_city) + ' · ' + first.code + (opt.segments.length > 1 ? ' + ' + opt.segments[opt.segments.length - 1].code : '');
      }
      function optionsOf(plan) {
        const page=candidatePages[plan?.direction];
        if(page && page.run_id) return page.items;
        return (plan?.options || []).filter(opt=>transportMode.value==='all'||opt.route_type===transportMode.value);
      }
      function coverageText(entry) {
        const names={flight_direct:'航空直达',train_direct:'铁路直达',flight_transfer:'航空中转',train_transfer:'铁路中转',air_rail:'空铁联合',location_catalog:'地点目录',combination_generation:'路线组合',surface_origin:'出发地接入',surface_destination:'目的地接入',surface_access:'异地枢纽接入'};
        const statuses={excluded_by_conditions:'按条件排除',partial_search:'已查部分范围',queried:'已查询',not_searched:'本轮额度或时间不足，未查询',unavailable:'查询未完成',ok:'已查询',empty:'本次无记录',failed:'查询失败',partial:'部分成功'};
        return (entry.from?entry.from+' → '+entry.to+' '+entry.date:(names[entry.kind]||'接入查询'))+' · '+(statuses[entry.status]||entry.status)+(entry.records!=null?' · '+entry.records+' 条记录':'');
      }
      function candidateBudgetText(opt) {
        const a=opt.budget_assessment;
        if(!a || a.status==='not_set')return '';
        return ({within:'预算预筛内，仍需全程核验',unknown:'费用缺项，预算待核实',over:'已知预留超出预算'})[a.status]+(a.estimated_total!=null?' · 全程预留约 '+money(a.estimated_total):'');
      }
      function surfaceText(link) { return link ? link.requested_city+' ⇄ '+link.via_city+' '+link.station+' · 地面接入 '+minutesText(link.leg.minutes)+' · '+(link.leg.cost_estimate==null?'费用待核实':money(link.leg.cost_estimate)+'（全组估算）')+'；按城市参考点计算' : ''; }
      function rejectedOf(plan) { return plan ? (plan.rejected || []) : []; }
      function budgetPercent(budget) {
        if (!budget || !budget.limit) return 0;
        return Math.min(100, Math.max(0, Math.round(budget.total / budget.limit * 100)));
      }
      function budgetRange(budget) {
        // 区间只覆盖已计入项目，有缺项时明确说明，不能作为整趟旅行的最高报价。
        if (!budget) return '';
        const range = budget.estimate_low !== null && budget.estimate_low !== undefined
          ? money(budget.estimate_low) + ' – ' + money(budget.estimate_high) : money(budget.total);
        return (budget.complete ? '费用参考：' : '已计入部分：') + range;
      }
      function pretty(value) { try { return JSON.stringify(value, null, 2); } catch (e) { return String(value); } }
      function hasPayload(ev) { return !!(ev && ev.payload && Object.keys(ev.payload).length); }
      function labelOfKey(key) {
        const map = { pace: '节奏', interest: '兴趣', hotel_area: '住宿区域', transport: '交通', diet: '饮食' };
        return map[key] || key;
      }
      function memoryMeta(memory) {
        // 把适用范围和条件展示给用户，避免限定偏好看起来像全局规则。
        const pieces = [memory.scope === 'destination' ? '目的地：' + memory.scope_value : memory.scope === 'trip' ? '仅本次旅行' : '未来旅行'];
        if (memory.subject && memory.subject !== 'self') pieces.push('主体：' + memory.subject);
        const party = { solo: '独自出行', with_parents: '带父母', with_children: '带孩子', family: '家庭出行', friends: '朋友同行' };
        if (memory.conditions?.party) pieces.push(party[memory.conditions.party] || memory.conditions.party);
        if (memory.conditions?.purpose) pieces.push(memory.conditions.purpose === 'business' ? '商务出行' : '休闲出行');
        if (memory.strength === 'constraint') pieces.push('明确限制');
        if (memory.expires_at) pieces.push('有效期至 ' + memory.expires_at.slice(0, 10));
        return pieces.join(' · ');
      }
      function runStat(key) {
        if (!view.value || !view.value.run) return 0;
        return view.value.run[key] || 0;
      }

      onMounted(async function() {
        await loadHealth();
        authRequired.value=!!health.value?.authenticationRequired;
        try{if(authRequired.value)await refreshSession();if(!authRequired.value||authUser.value)await loadWorkspace();}catch(e){authError.value=e.message;}
        authReady.value=true;
        setInterval(async function() {
          if (!selectedId.value || (authRequired.value&&!authUser.value)) return;
          if (busy.value) { await loadEvents(); return; }
          try {
            const id=selectedId.value;
            const wasPlanning = planning.value;
            const data=await request('/api/trips/' + id);
            if(selectedId.value!==id)return;
            view.value=data;
            if (wasPlanning && !planning.value) await loadTrips();
            await loadEvents();
            await loadHistory();
            await loadTripCollaboration();
          } catch (e) { /* 静默 */ }
        }, 5000);
      });

      return {
        authRequired,authUser,authReady,authBusy,authError,authMode,authForm,authenticate,logout,
        invitations,collabMembers,collabProposals,collabError,inviteName,proposalNote,proposalBudget,isSharedTrip,sendInvite,acceptInvite,sendCollabProposal,decideCollabProposal,
        proposalKind,proposalDays,collabBusy,collabStatus,collabScope,
        planning, queueStatus, queueBusy, cancelPlanningTask, conditionUpdates, conditionFields, recalcLabels, conditionAction, conditionVersions, conditionSummary, transportAudit,
        transportMode, candidateBudget, candidatePages, candidateLoading, candidateErrors, loadCandidates, coverageText, candidateBudgetText, surfaceText,
        itineraryDays,selectedItineraryDay,selectedItemId,routePanelOpen,routePlaces,selectedRoutePlace,focusItineraryItem,toggleRoutePanel,
        editorOpen,editorError,editorSaving,editorItems,poiCandidates,newPoi,editorMapItems,editorDayTotal,editableItem,openDayEditor,addEditorPoi,saveDayEditor,
        coverPhoto, photoFor, photoPending, photoFailed, selectedPhoto, largePhotoFailed, photoDialog, openPhoto,
        exportOpen, exporting, exportError, openExport, downloadExport, savePlan,
        chatText, chatError, optimisticMessage, conversation, historyRows, chatMessages, historyLoading, historyError, historyMore,
        sidebarOpen, sidebarCollapsed, toggleSidebar, submitText, drawerOpen, resultTab, resultScroll, mobilePanel, showPlan, hasPlan, hasResults, resultTabs, currentStatus, composerMode, composerPlaceholder,
        attachment, quickDates, datesOpen, loadHistory, usePrompt, demoPrompt, chooseAttachment, sendChat, composerKey, sendDates,
        navigation, activeSection, modeText, workflowSteps, workflowIndex, tripDayCount, workspaceHeadline, workspaceDescription, agentCards, navigate, prepareGuide, openEvidence, detailsOpen, selectedDay, focusedEvidence,
        trips, selectedId, view, events, activeTab, busy, notice, noticeType, showCreate, showReqEdit,
        answer, revisionText, review, evidenceFilter, health, form, reqForm, docForm, memoryForm,
        pending, pendingQuestions, configIssues, canEditRequirements, displayVersion, displayVersionTitle,
        activeIssues, outboundPlan, returnPlan, offlineTransport, filteredEvidence, diffCost, runMode,
        proposalScopeText, loadTrips, refresh, selectTrip, startNew, fillDemo, createTrip, toggleReqEdit,
        saveRequirements, sendAnswer, respond, sendRevision, sendMessage, loadEvents, addDocument,
        uploadDocument, loadDemoGuide, reviewDocument, confirmMemory, rejectMemory, deleteMemory, editMemory,
        saveMemory, memoryMeta, diffCount, conflictReasons, money, timeOf, dateTime, minutesText, intercityMinutes, stageLabel,
        stageBadge, paceLabel, typeLabel, factLabel, itemIcon, modeLabel, optionTitle, optionsOf,
        rejectedOf, budgetPercent, budgetRange, pretty, hasPayload, labelOfKey, runStat,
        taskTrace, traceTaskId, traceError, loadTaskTrace, traceDuration, tracePhase, slowestTrace
      };
    }
  }).mount('#app');
