FROM python:3.11-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY covershift ./covershift
COPY evals ./evals
ENV COVERSHIFT_DATA=/data
EXPOSE 8000
CMD ["uvicorn", "covershift.api:app", "--host", "0.0.0.0", "--port", "8000"]
