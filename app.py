import os

# Nonaktifkan SSR Gradio agar halaman utama '/' menyajikan static/index.html dan '/api/*' berjalan normal.
os.environ.setdefault("GRADIO_SSR_MODE", "false")

try:
    import spaces
except ImportError:
    class _SpacesStub:
        @staticmethod
        def GPU(fn=None, **_kwargs):
            return fn if fn is not None else (lambda f: f)

    spaces = _SpacesStub()

import gradio as gr
from backend.main import configure_app

app = gr.Server(title="AI-Powered Data Analytics Chatbot")
configure_app(app)


@app.api(name="ping_gpu")
@spaces.GPU
def ping_gpu(text: str = "ok") -> str:
    return f"Analytics Chatbot ZeroGPU ready: {text}"


if __name__ == "__main__":
    app.launch()
