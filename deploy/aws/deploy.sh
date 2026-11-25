#!/usr/bin/env bash
# Build, push and deploy the Prior Authorization API to AWS (ECS Fargate + RDS).
#
#   STACK_NAME=prior-auth AWS_REGION=us-east-1 deploy/aws/deploy.sh [extra Key=Value parameters]
#
# e.g. a demo stack with dev tokens:   deploy/aws/deploy.sh EnableDevTokens=true
#
# Order matters, so this is a script rather than a single `cloudformation deploy`:
#   1. build and push the image (tagged with the git commit)
#   2. point only the migrate task at the new image (first deploy: create the stack with
#      0 API tasks, since there is no schema yet)
#   3. run migrations + seed as a one-shot ECS task and fail the deploy if it fails
#   4. roll the API service to the new image; CloudFormation waits until it is stable,
#      and the ECS circuit breaker rolls back if new tasks never pass /readyz
#
# Requires: aws CLI v2, docker, git. Uses whatever AWS credentials the CLI is configured with.
set -euo pipefail

STACK_NAME="${STACK_NAME:-prior-auth}"
AWS_REGION="${AWS_REGION:-$(aws configure get region || true)}"
AWS_REGION="${AWS_REGION:?set AWS_REGION}"
API_DESIRED_COUNT="${API_DESIRED_COUNT:-2}"
REPO_NAME="${REPO_NAME:-prior-auth-api}"
EXTRA_PARAMS=("$@")

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
TEMPLATE="$ROOT/deploy/aws/stack.yaml"
export AWS_REGION AWS_DEFAULT_REGION="$AWS_REGION"

ACCOUNT_ID="$(aws sts get-caller-identity --query Account --output text)"
REGISTRY="$ACCOUNT_ID.dkr.ecr.$AWS_REGION.amazonaws.com"
TAG="${IMAGE_TAG:-$(git -C "$ROOT" rev-parse --short HEAD 2>/dev/null || date +%Y%m%d%H%M%S)}"
IMAGE="$REGISTRY/$REPO_NAME:$TAG"

log() { printf '\n==> %s\n' "$*"; }

stack_output() {
    aws cloudformation describe-stacks --stack-name "$STACK_NAME" \
        --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text
}

cfn_deploy() {
    aws cloudformation deploy --stack-name "$STACK_NAME" --template-file "$TEMPLATE" \
        --capabilities CAPABILITY_IAM --no-fail-on-empty-changeset \
        --parameter-overrides "$@" ${EXTRA_PARAMS[@]+"${EXTRA_PARAMS[@]}"}
}

# --- 1. Image -----------------------------------------------------------------------------
log "Building and pushing $IMAGE"
aws ecr describe-repositories --repository-names "$REPO_NAME" >/dev/null 2>&1 ||
    aws ecr create-repository --repository-name "$REPO_NAME" \
        --image-scanning-configuration scanOnPush=true >/dev/null
aws ecr get-login-password | docker login --username AWS --password-stdin "$REGISTRY"
# Fargate tasks are X86_64 (see stack.yaml); build for that even on an ARM laptop.
docker build --platform linux/amd64 --target runtime -t "$IMAGE" "$ROOT"
docker push "$IMAGE"

# --- 2. Infrastructure, migrate task on the new image ----------------------------------------
if aws cloudformation describe-stacks --stack-name "$STACK_NAME" >/dev/null 2>&1; then
    log "Updating stack $STACK_NAME (migrate task only)"
    cfn_deploy MigrateImageUri="$IMAGE"
else
    log "Creating stack $STACK_NAME (takes ~15 minutes, mostly RDS)"
    cfn_deploy ApiImageUri="$IMAGE" MigrateImageUri="$IMAGE" ApiDesiredCount=0
fi

# --- 3. Migrations ------------------------------------------------------------------------
log "Running migrations"
TASK_ARN="$(aws ecs run-task \
    --cluster "$(stack_output ClusterName)" \
    --task-definition "$(stack_output MigrateTaskDefinitionArn)" \
    --launch-type FARGATE \
    --network-configuration "awsvpcConfiguration={subnets=[$(stack_output PrivateSubnets)],securityGroups=[$(stack_output AppSecurityGroup)],assignPublicIp=DISABLED}" \
    --query 'tasks[0].taskArn' --output text)"
aws ecs wait tasks-stopped --cluster "$(stack_output ClusterName)" --tasks "$TASK_ARN"
EXIT_CODE="$(aws ecs describe-tasks --cluster "$(stack_output ClusterName)" --tasks "$TASK_ARN" \
    --query 'tasks[0].containers[0].exitCode' --output text)"
if [ "$EXIT_CODE" != "0" ]; then
    echo "Migration task failed (exit code $EXIT_CODE). Logs: CloudWatch group $(stack_output LogGroupName), stream prefix 'migrate'." >&2
    exit 1
fi

# --- 4. API -------------------------------------------------------------------------------
log "Rolling the API service to $IMAGE"
cfn_deploy ApiImageUri="$IMAGE" MigrateImageUri="$IMAGE" ApiDesiredCount="$API_DESIRED_COUNT"

URL="$(stack_output ApiUrl)"
log "Deployed: $URL  (docs: $URL/docs, readiness: $URL/readyz)"
