sub init()
  m.poster = m.top.findNode("poster")
  m.label = m.top.findNode("label")
  m.ring = m.top.findNode("ring")
  m.top.observeField("itemContent", "onContent")
  m.top.observeField("focusPercent", "onFocus")
end sub

sub onContent()
  c = m.top.itemContent
  if c = invalid then return
  m.poster.uri = c.hdPosterUrl
  m.label.text = c.title
end sub

sub onFocus()
  f = m.top.focusPercent
  m.ring.visible = (f > 0.01)
  m.ring.opacity = 0.18 * f
end sub
