"""Local-only Reflex locator. Model output never carries executable tool calls."""
import base64
import http.client
import io
import json
import re


class Reflex:
    def __init__(self, port, *, prompt=None, timeout=8):
        if type(port) is not int or not 1 <= port <= 65535 or not 0 < timeout <= 60:
            raise ValueError("Invalid loopback port or timeout")
        self.port, self.timeout = port, timeout
        self.prompt = prompt or ("Locate one GUI target. Reply only CLICK(x,y) using "
                                 "integer coordinates from 0 through 999 normalized per axis.")

    def __call__(self, image, goal):
        buf = io.BytesIO()
        image.save(buf, "PNG")
        url = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
        messages = [
            {"role": "system", "content": self.prompt+"\nGoal: "+goal},
            {"role": "user", "content": [{"type": "image_url", "image_url": {"url": url}}]},
        ]
        body = json.dumps(dict(model="reflex", messages=messages, temperature=0,
                               max_tokens=32, stream=False, seed=42))
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=self.timeout)
        try:
            conn.request("POST", "/v1/chat/completions", body, {"Content-Type": "application/json"})
            response = conn.getresponse()
            if response.status != 200:
                raise ValueError("Local inference failed")
            text = json.loads(response.read(65536))["choices"][0]["message"]["content"]
        finally:
            conn.close()
        match = re.fullmatch(r"CLICK\(\s*([0-9]{1,3})\s*,\s*([0-9]{1,3})\s*\)", text.strip())
        if not match:
            raise ValueError("No single click candidate")
        return tuple(int(v)*size//1000 for v, size in zip(match.groups(), image.size))


class DinoGuard:
    """Optional global visual consistency check alongside exact local pixels."""
    def __init__(self, directory, device="cuda"):
        import torch
        from transformers import Dinov2Model
        self.torch = torch
        self.model = Dinov2Model.from_pretrained(directory, local_files_only=True).eval().to(device)

    def __call__(self, image):
        import numpy as np
        t = self.torch
        with t.inference_mode():
            x = t.from_numpy(np.array(image.resize((224, 224)))).to(self.model.device).float()/255
            x = (x-x.new_tensor([.485, .456, .406]))/x.new_tensor([.229, .224, .225])
            features = self.model(pixel_values=x.permute(2, 0, 1)[None]).last_hidden_state[:, 1:]
            return t.nn.functional.normalize(features, dim=-1).cpu()

    @staticmethod
    def matches(a, b):
        return (a*b).sum(-1).mean().item() >= .88
