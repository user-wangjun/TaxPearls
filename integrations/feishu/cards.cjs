'use strict';

// Shared by the account bridge, task lists and the standalone probe.
// Colors follow the light and dark workspace.css surfaces and typography.
const colors = {
  'cus-heading': {light_mode:'rgba(218,236,248,1)', dark_mode:'rgba(50,65,80,1)'},
  'cus-title': {light_mode:'rgba(15,76,92,1)', dark_mode:'rgba(239,244,248,1)'},
  'cus-card': {light_mode:'rgba(234,243,248,1)', dark_mode:'rgba(33,40,48,1)'},
  'cus-ink': {light_mode:'rgba(22,50,60,1)', dark_mode:'rgba(239,244,248,1)'},
  'cus-status': {light_mode:'rgba(27,106,128,1)', dark_mode:'rgba(177,202,230,1)'},
  'cus-muted': {light_mode:'rgba(77,100,109,1)', dark_mode:'rgba(199,204,211,1)'},
};

const plain = content => ({tag:'plain_text', content});
const line = (content, text_color) => ({tag:'div', text:{...plain(content), text_color}});
const button = (label, value, type = 'default') => ({tag:'button', text:plain(label), type, value});
const linkButton = (label, url, type = 'default') => ({tag:'button', text:plain(label), type, url});

function section({text, status, detail, action}) {
  const elements = [line(text, 'cus-ink')];
  if (status) elements.push(line(status, 'cus-status'));
  if (detail) elements.push(line(detail, 'cus-muted'));
  const columns = [{tag:'column', width:'weighted', weight:4, elements}];
  // Feishu rejects an action wrapper in a column. Insert the button directly.
  if (action) columns.push({tag:'column', width:'auto', vertical_align:'center', elements:[action]});
  return {tag:'column_set', flex_mode:'none', horizontal_spacing:'small', background_style:'cus-card', columns};
}

function card(title, body, actions = [], {summary, note} = {}) {
  // Only fixed application titles use Markdown. Keep all business data plain text.
  const heading = [{tag:'markdown', content:`**${title}**`, font_color:'cus-title'}];
  if (summary) heading.push(line(summary, 'cus-muted'));
  const rows = typeof body === 'string' ? [{text:body}] : body;
  const elements = [
    {tag:'column_set', flex_mode:'none', background_style:'cus-heading', columns:[
      {tag:'column', width:'weighted', weight:1, elements:heading},
    ]},
    ...rows.map(section),
  ];
  if (actions.length) elements.push({tag:'action', actions});
  if (note) elements.push({tag:'note', elements:[plain(note)]});
  return {config:{wide_screen_mode:true, summary:{content:title}, style:{color:colors}}, elements};
}

module.exports = {card, button, linkButton};
