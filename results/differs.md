# Differences and errors

A DIFFERS can be a mistake in the check. Read the log line before reporting it.

| Group | Check | Verdict | Expected | Got | Log line | Request ids |
| - | - | - | - | - | - | - |
| b1 | documented limits in the headers | DIFFERS | 120 requests and 600,000 tokens a minute | ('300', '2400000') | b1.jsonl:11 | fe16646d48de45d6a2dc26032231ae35 |
| b2 | the message names the field | DIFFERS | the message names the field | not named: ['tool_choice web_search', 'part input_image by file_id'] | b2.jsonl:55 |  |
| b7 | an index of no project | DIFFERS | 403 permission_error | 400 type=invalid_request_error code=index_not_found message=X-Moss-Indexes names an index not found in this project: nope-a419e848 | b7.jsonl:11 | ba16a97e0438438dbba893a50844ff00 |
| b7 | moss_search refuses an index outside the project | DIFFERS | 403 permission_error | 400 type=invalid_request_error code=index_not_found message=moss_search names an index not found in this project: nope-6afde0 | b7.jsonl:23 | 7587582df84b4b419a45c29cc4701cfe |
| b8 | change the document | DIFFERS | job completed | 202 building | b8.jsonl:14 |  |
| b8 | same question, cache off: the new value | DIFFERS | 58 | '41' on try 6 | b8.jsonl:23 | dab3f70c51174fa8b4a125ede10d56ab |
| b8 | addDocs answers 200 with a job id | DIFFERS | 200 and a jobId | 202 building | b8.jsonl:41 |  |
