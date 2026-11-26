sub init()
  m.grid = m.top.findNode("grid")
  m.hint = m.top.findNode("hint")
  m.video = m.top.findNode("video")
  m.status = m.top.findNode("status")
  buildGrid()
  m.grid.observeField("itemSelected", "onItemSelected")
  m.video.observeField("state", "onVideoState")
  m.video.observeField("position", "onVideoPosition")
  m.grid.setFocus(true)
end sub

sub buildGrid()
  raw = ReadAsciiFile("pkg:/data/catalog.json")
  data = ParseJson(raw)
  root = CreateObject("roSGNode", "ContentNode")
  for each it in data.items
    node = root.createChild("ContentNode")
    node.title = it.title
    node.hdPosterUrl = it.poster
    node.addField("videoUrl", "string", false)
    node.videoUrl = it.video
  end for
  m.grid.content = root
  m.hint.text = root.getChildCount().toStr() + " titulos listos · OK para reproducir"
end sub

sub onItemSelected()
  item = m.grid.content.getChild(m.grid.itemSelected)
  if item = invalid then return
  if item.videoUrl = "" then
    m.hint.text = item.title + ": sin enlace de video"
    return
  end if
  play(item)
end sub

sub play(item as object)
  m.grid.visible = false
  m.hint.visible = false
  m.top.findNode("brand").visible = false
  m.top.findNode("tagline").visible = false
  m.video.visible = true
  m.status.visible = true
  m.status.text = "Cargando " + item.title + "..."
  c = CreateObject("roSGNode", "ContentNode")
  c.streamFormat = "mp4"
  c.url = item.videoUrl
  c.title = item.title
  m.video.content = c
  m.video.control = "play"
  m.video.setFocus(true)
end sub

sub onVideoState()
  st = m.video.state
  if st = "playing" then
    m.status.visible = false
  else if st = "buffering" then
    m.status.visible = true
    m.status.text = "Cargando..."
  else if st = "error" then
    m.status.visible = true
    m.status.text = "No se pudo reproducir. BACK para volver."
  else if st = "finished" then
    stopPlayback()
  end if
end sub

sub onVideoPosition()
  if m.video.state = "playing" then m.status.visible = false
end sub

sub stopPlayback()
  m.video.control = "stop"
  m.video.visible = false
  m.status.visible = false
  m.grid.visible = true
  m.hint.visible = true
  m.top.findNode("brand").visible = true
  m.top.findNode("tagline").visible = true
  m.grid.setFocus(true)
end sub

function onKeyEvent(key as string, press as boolean) as boolean
  if press and key = "back" and m.video.visible then
    stopPlayback()
    return true
  end if
  return false
end function
