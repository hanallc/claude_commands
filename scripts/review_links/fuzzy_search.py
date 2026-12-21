"""Match the filter words of the Studio and Review pages with a small number of typing errors.

The server and the page script use the same rule:

1. Empty words match every row.
2. The words match when one text contains them exactly.
3. Otherwise each typed word must be near one word of one text.
   Words break at ASCII spaces and marks.
   A word is near when it is inside the text word, or when the text word,
   or its start of the same length, is at most `allowed_errors` edits away.
   One edit adds, removes, changes, or swaps two adjacent letters.
   A number, and a word of fewer than ONE_ERROR_FROM letters, allows no edit.
"""

from __future__ import annotations

import functools
import json
import re
from collections.abc import Iterable

ONE_ERROR_FROM = 4
TWO_ERRORS_FROM = 8
# Words break only at ASCII marks and spaces. A Unicode class would depend on the
# Unicode version of Python or of the browser, and the two answers would differ.
WORD_BREAK = r"[\x00-\x2f\x3a-\x40\x5b-\x60\x7b-\x7f]+"
_WORD_BREAK = re.compile(WORD_BREAK)
_NUMBER = re.compile(r"[0-9]+")
# The rows of one filter share most words, so each pair is compared once.
_PAIR_CACHE_SIZE = 1 << 16


def allowed_errors(word: str) -> int:
    if len(word) < ONE_ERROR_FROM or _NUMBER.fullmatch(word):
        return 0
    return 1 if len(word) < TWO_ERRORS_FROM else 2


def edit_distance(first: str, second: str, limit: int) -> int:
    """Return the edit distance with adjacent swaps, or `limit + 1` when it is larger than `limit`."""
    if abs(len(first) - len(second)) > limit:
        return limit + 1
    before: list[int] = []
    row = list(range(len(second) + 1))
    for i in range(1, len(first) + 1):
        current = [i] + [0] * len(second)
        for j in range(1, len(second) + 1):
            current[j] = min(row[j] + 1, current[j - 1] + 1, row[j - 1] + (first[i - 1] != second[j - 1]))
            if i > 1 and j > 1 and first[i - 1] == second[j - 2] and first[i - 2] == second[j - 1]:
                current[j] = min(current[j], before[j - 2] + 1)
        # A swap reads two rows back, so both rows must be over the limit before the answer is known.
        if min(current) > limit and min(row) > limit:
            return limit + 1
        before, row = row, current
    return min(row[-1], limit + 1)


@functools.lru_cache(maxsize=_PAIR_CACHE_SIZE)
def _near_word(word: str, candidate: str, limit: int) -> bool:
    return (edit_distance(word, candidate, limit) <= limit
            or edit_distance(word, candidate[:len(word)], limit) <= limit)


def _near(word: str, shown: list[str], text_words: set[str]) -> bool:
    # A typed word holds no break mark, so a match inside a whole text is a match inside one of its words.
    if any(word in text for text in shown):
        return True
    limit = allowed_errors(word)
    return limit > 0 and any(_near_word(word, candidate, limit) for candidate in text_words)


def matches(words: str, texts: Iterable[str]) -> bool:
    """Return whether the folded filter words match the folded row texts."""
    shown = [text for text in texts if text]
    if not words or any(words in text for text in shown):
        return True
    typed = [part for part in _WORD_BREAK.split(words) if part]
    if not typed:
        return False
    text_words = {part for text in shown for part in _WORD_BREAK.split(text) if part}
    return all(_near(word, shown, text_words) for word in typed)


SCRIPT = (r'''
const fuzzyErrorsFrom=''' + json.dumps((ONE_ERROR_FROM, TWO_ERRORS_FROM)) + r''';
const fuzzyWordBreak=new RegExp(''' + json.dumps(WORD_BREAK) + r''');
const fuzzyPairCacheUnits=''' + json.dumps(_PAIR_CACHE_SIZE) + r''';
let fuzzyQuery='',fuzzyPairs={comparisons:new Map(),units:0};
function fuzzyPairsFor(query){
 if(query!==fuzzyQuery){
  fuzzyQuery=query;
  fuzzyPairs={comparisons:new Map(),units:0};
 }
 return fuzzyPairs;
}
function fuzzyAllowedErrors(word){
 if(word.length<fuzzyErrorsFrom[0] || /^[0-9]+$/.test(word.join(''))) return 0;
 return word.length<fuzzyErrorsFrom[1] ? 1 : 2;
}
function fuzzyDistance(first,second,limit,trace){
 // Index the band by j - i. The edge cells hold costs outside the band.
 const over=limit+1,center=limit+1,width=2*center+1;
 if(Math.abs(first.length-second.length)>limit) return over;
 let older=new Uint8Array(width).fill(over),previous=new Uint8Array(width).fill(over);
 for(let j=0;j<=Math.min(limit,second.length);j++) previous[center+j]=j;
 trace?.set(previous);
 for(let i=1;i<=first.length;i++){
  const start=Math.max(0,i-limit),end=Math.min(second.length,i+limit);
  const left=center+start-i,right=center+end-i;
  older.fill(over,0,left);
  older.fill(over,right+1);
  if(start===0) older[left]=i;
  for(let j=Math.max(1,start);j<=end;j++){
   // A swap reads the old cost at this index before the write.
   const index=center+j-i;
   let cost=Math.min(over,previous[index+1]+1,older[index-1]+1,previous[index]+(first[i-1]!==second[j-1]));
   if(i>1 && j>1 && first[i-1]===second[j-2] && first[i-2]===second[j-1])
    cost=Math.min(cost,older[index]+1);
   older[index]=cost;
  }
  if(older.every(cost=>cost===over) && previous.every(cost=>cost===over)) return over;
  trace?.set(older,i*width);
  [older,previous]=[previous,older];
 }
 return previous[center+second.length-first.length];
}
function fuzzyComparison(pairs,word,candidate,limit){
 const key=word.join('')+'\0'+candidate;
 const cached=pairs.comparisons.get(key);
 if(cached!==undefined) return cached;
 const distance=fuzzyDistance(word,[...candidate],limit);
 const comparison=distance<=limit ? {distance,length:candidate.length,gaps:undefined} : null;
 if(key.length>fuzzyPairCacheUnits) return comparison;
 if(pairs.units+key.length>fuzzyPairCacheUnits){
  pairs.comparisons.clear();
  pairs.units=0;
 }
 pairs.comparisons.set(key,comparison);
 pairs.units+=key.length;
 return comparison;
}
function fuzzyWordMatch(pairs,word,candidate,limit,preferCloser=false){
 // With one edit, at least one of the first two letters must survive in the first two positions.
 if(limit===1){
  const [first,second]=candidate;
  if(first!==word[0] && first!==word[1] && second!==word[0] && second!==word[1]) return null;
 }
 const full=fuzzyComparison(pairs,word,candidate,limit);
 if(full && !preferCloser) return full;
 const prefix=[...candidate].slice(0,word.length).join('');
 if(prefix===candidate) return full;
 const start=fuzzyComparison(pairs,word,prefix,limit);
 return start && (!full || start.distance<full.distance) ? start : full;
}
/** Match folded filter words against folded row texts; `fuzzy_search.py` holds the same rule. */
function fuzzyMatches(words,texts){
 const pairs=fuzzyPairsFor(words);
 const shown=texts.filter(Boolean);
 if(!words || shown.some(text=>text.includes(words))) return true;
 const typed=words.split(fuzzyWordBreak).filter(Boolean);
 if(!typed.length) return false;
 return typed.every(joined=>{
  if(joined!==words && shown.some(text=>text.includes(joined))) return true;
  const word=[...joined],limit=fuzzyAllowedErrors(word);
  if(!limit) return false;
  for(const text of shown){
   for(const candidate of text.split(fuzzyWordBreak)){
    if(candidate.length>=word.length-limit && fuzzyWordMatch(pairs,word,candidate,limit)) return true;
   }
  }
  return false;
 });
}
''')

HIGHLIGHT_SCRIPT = r'''
function fuzzyAlignmentGaps(first,candidate,limit){
 const second=[...candidate];
 const center=limit+1,width=2*center+1;
 const trace=new Uint8Array((first.length+1)*width);
 fuzzyDistance(first,second,limit,trace);
 const at=(i,j)=>trace[i*width+center+j-i];
 // Only edits that leave candidate letters unmarked need a gap.
 const gaps=[];
 let i=first.length,j=second.length,end=candidate.length;
 const skip=()=>{
  const start=end-second[--j].length;
  gaps.push([start,end]);
  end=start;
 };
 while(i && j){
  const cost=at(i,j);
  if(first[i-1]===second[j-1] && cost===at(i-1,j-1)){
   end-=second[--j].length;i--;
  }else if(i>1 && j>1 && first[i-1]===second[j-2] && first[i-2]===second[j-1] &&
           cost===at(i-2,j-2)+1){
   end-=second[j-1].length+second[j-2].length;i-=2;j-=2;
  }else if(cost===at(i,j-1)+1){
   skip();
  }else if(cost===at(i-1,j)+1){
   i--;
  }else{
   skip();i--;
  }
 }
 if(end) gaps.push([0,end]);
 return gaps;
}
function fuzzyHighlightTerms(words,text){
 if(text.includes(words)) return [words];
 return [...new Set(words.split(fuzzyWordBreak).filter(Boolean))];
}
const fuzzyMarkSelector='mark[data-search-match]';
const fuzzyMarkedText=new WeakMap();
function clearFuzzyMarks(element){
 const parents=new Set();
 for(const mark of element.querySelectorAll(fuzzyMarkSelector)){
  parents.add(mark.parentNode);
  mark.replaceWith(...mark.childNodes);
 }
 for(const parent of parents) parent.normalize();
}
function fuzzyLetterMask(source,words,foldCharacter,pairs){
 const offsets=[];
 let text='',offset=0;
 for(const character of source){
  const folded=foldCharacter(character),end=offset+character.length;
  for(let i=0;i<folded.length;i++) offsets.push([offset,end]);
  text+=folded;offset=end;
 }
 const marked=new Uint8Array(source.length);
 const mark=(from,to)=>marked.fill(1,offsets[from][0],offsets[to-1][1]);
 for(const word of fuzzyHighlightTerms(words,text)){
  const exact=text.indexOf(word);
  if(exact!==-1){
   for(let start=exact;start!==-1;start=text.indexOf(word,start+1)) mark(start,start+word.length);
   continue;
  }
  const letters=[...word];
  const limit=fuzzyAllowedErrors(letters);
  if(!limit) continue;
  let end=0;
  for(const candidate of text.split(fuzzyWordBreak).filter(Boolean)){
   const start=text.indexOf(candidate,end);
   end=start+candidate.length;
   const match=fuzzyWordMatch(pairs,letters,candidate,limit,true);
   if(!match) continue;
   const gaps=match.gaps ??= fuzzyAlignmentGaps(letters,candidate.slice(0,match.length),limit);
   let stop=match.length;
   for(const [from,to] of gaps){
    if(to<stop) mark(start+to,start+stop);
    stop=from;
   }
   if(stop) mark(start,start+stop);
  }
 }
 return marked;
}
// A mark splits a text node. Keep both ends of a selection at the same text offsets.
function fuzzySelectionPoint(field,node,offset){
 if(!field.contains(node)) return ()=>[node,offset];
 const range=document.createRange();
 range.selectNodeContents(field);
 range.setEnd(node,offset);
 let remaining=range.toString().length;
 return ()=>{
  const walker=document.createTreeWalker(field,NodeFilter.SHOW_TEXT);
  while(walker.nextNode()){
   const text=walker.currentNode;
   if(remaining<=text.length) return [text,remaining];
   remaining-=text.length;
  }
  return [field,field.childNodes.length];
 };
}
function fuzzyHighlighter(query,foldCharacter,selection){
 const pairs=fuzzyPairsFor(query);
 return (element,words=query)=>{
  const source=element.textContent;
  const previous=fuzzyMarkedText.get(element);
  if(previous?.source===source && previous.words===words && previous.firstChild===element.firstChild) return;
  const mask=words && fuzzyLetterMask(source,words,foldCharacter,pairs);
  if(!mask && !element.querySelector(fuzzyMarkSelector)) return;
  let restore;
  if(selection && (element.contains(selection.anchorNode) || element.contains(selection.focusNode))){
   const anchor=fuzzySelectionPoint(element,selection.anchorNode,selection.anchorOffset);
   const focus=fuzzySelectionPoint(element,selection.focusNode,selection.focusOffset);
   restore=()=>selection.setBaseAndExtent(...anchor(),...focus());
  }
  clearFuzzyMarks(element);
  if(mask) applyFuzzyMarks(element,mask);
  restore?.();
  fuzzyMarkedText.set(element,{source,words,firstChild:element.firstChild});
 };
}
function applyFuzzyMarks(element,marked){
 if(!marked.includes(1)) return;
 const walker=document.createTreeWalker(element,NodeFilter.SHOW_TEXT),nodes=[];
 while(walker.nextNode()) nodes.push(walker.currentNode);
 let offset=0;
 for(const node of nodes){
  const value=node.data,end=offset+value.length;
  if(marked.subarray(offset,end).includes(1)){
   const replacement=document.createDocumentFragment();
   for(let start=offset;start<end;){
    let stop=start+1;
    while(stop<end && marked[stop]===marked[start]) stop++;
    const part=value.slice(start-offset,stop-offset);
    if(marked[start]){
     const match=document.createElement('mark');
     match.dataset.searchMatch='';match.textContent=part;replacement.append(match);
    }else replacement.append(part);
    start=stop;
   }
   node.replaceWith(replacement);
  }
  offset=end;
 }
}
'''
