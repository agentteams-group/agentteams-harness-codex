"""One native exec request followed by a terminal Responses event."""
import json
from http.server import BaseHTTPRequestHandler


class Model(BaseHTTPRequestHandler):
    sent_tool = False
    requests = []

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        type(self).requests.append(request)
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.end_headers()
        def send(kind, **value):
            self.wfile.write(('event: ' + kind + '\ndata: ' + json.dumps({'type': kind, **value}) + '\n\n').encode())
            self.wfile.flush()
        rid = 'resp_' + str(len(self.requests))
        response = {'id': rid, 'object': 'response', 'status': 'in_progress', 'output': []}
        send('response.created', response=response)
        instructions = request.get('instructions', '')
        feedback_text = None
        if not request.get('tools'):
            if 'PUBLIC_PROGRESS' in instructions:
                feedback_text = 'PASS'
            elif 'latest message' in instructions and 'SUPPLEMENT_HANGZHOU' in json.dumps(request.get('input')):
                feedback_text = 'I will include Hangzhou when the original check finishes.'
        if feedback_text:
            item = {'id': 'msg_public_progress', 'type': 'message', 'role': 'assistant', 'status': 'completed',
                'content': [{'type': 'output_text', 'text': feedback_text, 'annotations': []}]}
        elif not type(self).sent_tool:
            type(self).sent_tool = True
            names = [t.get('name') for t in request.get('tools', [])]
            if getattr(self, 'code_mode', False):
                assert 'exec' in names, names
                code = 'text((await tools.exec_command(' + json.dumps({'cmd': self.tool_command}) + ')).output)'
                item = {'id': 'ctc_control', 'type': 'custom_tool_call', 'call_id': 'call_control',
                        'name': 'exec', 'input': code}
            else:
                assert 'exec_command' in names, names
                item = {'id': 'fc_control', 'type': 'function_call', 'call_id': 'call_control',
                    'name': 'exec_command', 'arguments': json.dumps({'cmd': self.tool_command, 'yield_time_ms': 10000})}
        else:
            item = {'id': 'msg_continued', 'type': 'message', 'role': 'assistant', 'status': 'completed',
                'content': [{'type': 'output_text', 'text': 'CONTINUED_OK', 'annotations': []}]}
        output = []
        if not feedback_text and type(self).sent_tool and item.get('type') == 'message' and getattr(type(self), 'reasoning_summary', None):
            reasoning = {'id': 'reasoning_fixture', 'type': 'reasoning', 'summary': [{'type': 'summary_text', 'text': type(self).reasoning_summary}]}
            send('response.output_item.added', output_index=0, item=reasoning)
            send('response.output_item.done', output_index=0, item=reasoning)
            output.append(reasoning)
        output.append(item)
        send('response.output_item.added', output_index=len(output) - 1, item=item)
        if feedback_text:
            send('response.output_text.done', item_id=item['id'], output_index=0, content_index=0, text=feedback_text)
        send('response.output_item.done', output_index=len(output) - 1, item=item)
        send('response.completed', response={**response, 'status': 'completed', 'output': output,
            'usage': {'input_tokens': 1, 'output_tokens': 1, 'total_tokens': 2}})

    def log_message(self, *_args):
        pass
