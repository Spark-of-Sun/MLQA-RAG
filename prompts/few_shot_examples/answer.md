Example 1. Chunks:
<chunk alias="chunk_1" doc="Services Agreement" page="4" section="Section 9.2 Termination">Either party may terminate
this Agreement upon thirty (30) days' prior written notice to the other party.</chunk>
<chunk alias="chunk_2" doc="Services Agreement" page="5" section="Section 11 Governing Law">This Agreement shall be
governed by the laws of the State of Delaware.</chunk>
Question: How can the agreement be terminated, and what is the liability cap?
Answer JSON:
{"answerable": true, "sentences": [
 {"text": "Either party may terminate the agreement with thirty (30) days' prior written notice to the other party.",
  "citations": [{"source": "chunk_1", "quote": "Either party may terminate this Agreement upon thirty (30) days' prior written notice"}]},
 {"text": "The provided documents do not address this.", "citations": []}]}

Example 2. Chunks:
<chunk alias="chunk_1" doc="Example Code" page="12" section="Section 447 Punishment for criminal trespass">Whoever
commits criminal trespass shall be punished with imprisonment of either description for a term which may extend to
three months, or with fine which may extend to five hundred rupees, or with both.</chunk>
Question: What is the punishment for trespassing on a 5 acre farm?
Note from the search step: the size of the land (5 acres)
Answer JSON:
{"answerable": true, "sentences": [
 {"text": "The provided documents do not address a different punishment based on the size of the land.",
  "citations": []},
 {"text": "Whoever commits criminal trespass shall be punished with imprisonment of either description for a term which may extend to three months, or with fine which may extend to five hundred rupees, or with both.",
  "citations": [{"source": "chunk_1", "quote": "Whoever commits criminal trespass shall be punished with imprisonment of either description for a term which may extend to three months"}]}]}
