from openai import OpenAI

client = OpenAI(
    base_url="http://localhost:11434/v1",
    api_key="EMPTY"
)

response = client.chat.completions.create(
    model="qwen3:4b",
    messages=[
        {"role": "user", "content": "대한민국의 수도는?"}
    ],
    extra_body={
        "chat_template_kwargs": {
            "enable_thinking": False
        }
    }
)

print(response.choices[0].message.content)
