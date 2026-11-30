"""Match the filter words of the Studio and Review pages with a small number of typing errors.

The server and the page script use the same rule:

1. Empty words match every row.
2. The words match when one text contains them exactly.
3. Otherwise each typed word must be near one word of one text.
   Words break at ASCII spaces and marks.
   A word is near when it is inside the text word, or when the text word,
   or its start of the same length, is at most `allowed_errors` edits away.
   One edit adds, removes, changes, or swaps two adjacent letters.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable

# A typed word of fewer letters must match exactly; numbers and short words stay exact.
ONE_ERROR_FROM = 4
TWO_ERRORS_FROM = 8
# Words break only at ASCII marks and spaces. A Unicode class would depend on the
# Unicode version of Python or of the browser, and the two answers would differ.
WORD_BREAK = r"[\x00-\x2f\x3a-\x40\x5b-\x60\x7b-\x7f]+"
_WORD_BREAK = re.compile(WORD_BREAK)


def allowed_errors(word: str) -> int:
    return 0 if len(word) < ONE_ERROR_FROM else 1 if len(word) < TWO_ERRORS_FROM else 2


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
        before, row = row, current
    return min(row[-1], limit + 1)


def _near(word: str, text_words: list[str]) -> bool:
    limit = allowed_errors(word)
    return any(word in candidate or (limit > 0 and (edit_distance(word, candidate, limit) <= limit
                                                     or edit_distance(word, candidate[:len(word)], limit) <= limit))
               for candidate in text_words)


def matches(words: str, texts: Iterable[str]) -> bool:
    """Return whether the folded filter words match the folded row texts."""
    shown = [text for text in texts if text]
    if not words or any(words in text for text in shown):
        return True
    text_words = [part for text in shown for part in _WORD_BREAK.split(text) if part]
    typed = [part for part in _WORD_BREAK.split(words) if part]
    return bool(typed) and all(_near(word, text_words) for word in typed)


SCRIPT = (r'''
const fuzzyErrorsFrom=''' + json.dumps((ONE_ERROR_FROM, TWO_ERRORS_FROM)) + r''';
const fuzzyWordBreak=new RegExp(''' + json.dumps(WORD_BREAK) + r''');
function fuzzyAllowedErrors(word){
 return word.length<fuzzyErrorsFrom[0] ? 0 : word.length<fuzzyErrorsFrom[1] ? 1 : 2;
}
function fuzzyDistance(first,second,limit){
 if(Math.abs(first.length-second.length)>limit) return limit+1;
 let before=[],row=[...Array(second.length+1).keys()];
 for(let i=1;i<=first.length;i++){
  const current=[i,...Array(second.length).fill(0)];
  for(let j=1;j<=second.length;j++){
   current[j]=Math.min(row[j]+1,current[j-1]+1,row[j-1]+(first[i-1]===second[j-1] ? 0 : 1));
   if(i>1 && j>1 && first[i-1]===second[j-2] && first[i-2]===second[j-1])
    current[j]=Math.min(current[j],before[j-2]+1);
  }
  [before,row]=[row,current];
 }
 return Math.min(row[second.length],limit+1);
}
/** Match folded filter words against folded row texts; `fuzzy_search.py` holds the same rule. */
function fuzzyMatches(words,texts){
 const shown=texts.filter(Boolean);
 if(!words || shown.some(text=>text.includes(words))) return true;
 const letters=text=>[...text];
 const textWords=shown.flatMap(text=>text.split(fuzzyWordBreak)).filter(Boolean).map(letters);
 const typed=words.split(fuzzyWordBreak).filter(Boolean).map(letters);
 return typed.length>0 && typed.every(word=>{
  const limit=fuzzyAllowedErrors(word),joined=word.join('');
  return textWords.some(candidate=>candidate.join('').includes(joined) || limit>0 &&
   (fuzzyDistance(word,candidate,limit)<=limit || fuzzyDistance(word,candidate.slice(0,word.length),limit)<=limit));
 });
}
''')
