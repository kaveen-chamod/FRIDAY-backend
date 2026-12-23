"""One provider per turn. Only the agent's permitted tools are offered."""
from __future__ import annotations
import json
from types import SimpleNamespace
from core.provider_settings import get_active_provider, get_provider_api_key
from core.ai_providers import _model
from google.genai import types


def schema(node):
    if not isinstance(node,dict):
        return {}
    result = {k:node[k] for k in ("description","required","enum") if node.get(k)}
    result["type"] = str(getattr(node.get("type"),"value",node.get("type","OBJECT"))).lower()
    if result["type"] == "object":
        result["properties"] = {name:schema(v) for name,v in (node.get("properties") or {}).items()}
    if result["type"] == "array":
        result["items"] = schema(node.get("items") or {"type":"STRING"})
    return result


def unpack(name, args, allowed):
    if name not in allowed or not isinstance(args,dict):
        raise ValueError("Invalid provider tool call")
    return types.Part(function_call=types.FunctionCall(name=name,args=args))


class TextTurn:
    def __init__(self, provider, declarations, system, contents):
        self.provider = provider
        self.system = system
        self.allowed = {d.name for d in declarations}
        self.tools = []
        for d in declarations:
            params = schema(d.parameters.model_dump(exclude_none=True)) if d.parameters else schema({})
            spec = dict(name=d.name,description=d.description or d.name)
            if provider=="openai":
                spec.update(type="function",parameters=params,strict=False)
            else:
                spec.update(input_schema=params)
            self.tools.append(spec)
        self.messages = []
        for turn in contents:
            text = "\n".join(p.text for p in turn.parts if p.text)
            if text:
                self.messages.append(dict(role="assistant" if turn.role=="model" else "user",content=text))
        self.pending = []
        self.key = get_provider_api_key(provider)
        if not self.key:
            raise RuntimeError("Selected text provider is not configured")
        self.model = _model(provider,"reasoning")

    def generate(self, contents):
        if self.pending:
            parts=contents[-1].parts
            if len(parts)!=len(self.pending):
                raise ValueError("Missing tool output")
            outputs=[]
            for (call_id,name),part in zip(self.pending,parts):
                if part.function_response.name!=name:
                    raise ValueError("Mismatched tool output")
                data=json.dumps(part.function_response.response,ensure_ascii=False)
                if self.provider=="openai":
                    self.messages.append(dict(type="function_call_output",call_id=call_id,output=data))
                else:
                    outputs.append(dict(type="tool_result",tool_use_id=call_id,content=data))
            if outputs:
                self.messages.append(dict(role="user",content=outputs))
            self.pending=[]
        calls=[]
        if self.provider=="openai":
            from openai import OpenAI
            with OpenAI(api_key=self.key,timeout=45,max_retries=0) as client:
                response=client.responses.create(model=self.model,input=self.messages,instructions=self.system,
                    tools=self.tools,store=False,max_output_tokens=2048)
            self.messages.extend(response.output)
            text=response.output_text
            for item in response.output:
                if item.type=="function_call":
                    calls.append(unpack(item.name,json.loads(item.arguments),self.allowed))
                    self.pending.append((item.call_id,item.name))
        elif self.provider=="anthropic":
            from anthropic import Anthropic
            with Anthropic(api_key=self.key,timeout=45,max_retries=0) as client:
                response=client.messages.create(model=self.model,messages=self.messages,system=self.system,
                    tools=self.tools,max_tokens=2048)
            self.messages.append(dict(role="assistant",content=response.content))
            text="\n".join(b.text for b in response.content if b.type=="text")
            for item in response.content:
                if item.type=="tool_use":
                    calls.append(unpack(item.name,item.input,self.allowed))
                    self.pending.append((item.id,item.name))
        else:
            raise ValueError("Unknown provider")
        if len({k for k,_ in self.pending})!=len(self.pending):
            raise ValueError("Duplicate tool call ID")
        return SimpleNamespace(text=text,candidates=[SimpleNamespace(content=types.Content(role="model",parts=calls))])
